"""Cable Juice Planner calculation engine.

The engine owns all runtime state (databases, charging plan, charging session, price
cache, ...) and runs in the worker thread of the config entry. Each call goes through
:meth:`CJPEngine.run_job` with a :class:`Snapshot` of Home Assistant data collected on
the event loop. Nothing in the engine touches Home Assistant: outputs (sensor states
and attributes, setting changes, events, notifications, database saves) are returned
in a :class:`JobResult` and published by the coordinator.

The integration does not control the charger or the car. Where the PyScript version
sent commands, the engine sets the action entities instead (``charger_action``, the
phase amps, ``charging_limit`` and the ``ev_request`` event), which the user's own
automations act on.

The algorithm is a port of ``ev.py`` split in parts:

* :mod:`engine.planner` - the charging plan and the overview markdown
* :mod:`engine.control`  - what to do right now, triggers, preheating, charging loss
* :mod:`engine.history`  - charging history, battery expenses, drive efficiency
* :mod:`engine.energy`   - power values, solar prediction, prices and the hourly databases
"""
from __future__ import annotations

import datetime
import logging
import threading
import time
from functools import partial
from typing import Any, Callable

import astral.sun

from ..utils.codec import encode
from ..const import (
    CHARGING_METHOD_OFF,
    CHARGING_METHOD_SMART,
    CHARGING_METHOD_WEEKLY,
    CHARGING_METHODS,
    DEFAULT_CHARGING_METHOD,
    PLANNING_METHODS,
    CHARGER_CHARGING_STATUS,
    CHARGER_COMPLETED_STATUS,
    CHARGER_NOT_READY_STATUS,
    CHARGER_PLUGGED_UNKNOWN_STATUS,
    CHARGER_READY_STATUS,
    ENTITY_UNAVAILABLE_STATES,
    EV_PLUGGED_STATES,
    EV_UNPLUGGED_STATES,
    NUMBER_SETTINGS,
    POWERWALL_CHARGING_TRIGGER,
    POWERWALL_DISCHARGING_TRIGGER,
    SOLAR_PRODUCTION_TRIGGER,
    WEEKDAYS,
    is_battery_simulation_enabled,
    is_charger_configured,
    is_ev_configured,
    is_powerwall_configured,
    is_public_charging_configured,
    is_solar_configured,
    normalize_state,
)
from .analysis.analysis import Analysis
from .control.control import Control
from .distance import Distance
from .workplan import Workplan
from .economy import Economy
from .whatif.engine_part import WhatIf
from .whatif.plan_part import WhatIfNoSolar
from .whatif.settings_part import WhatIfSettings
from .whatif.solar_part import WhatIfSolar
from .energy.energy import Energy
from .history.charging_history import ChargingHistory
from .loss import Loss
from .planner.planner import Planner
from .site import Site
from ..utils.formatting import format_charging_rule, translate
from ..utils.helpers import (
    day_of_week_text,
    end_of_day,
    float_or_none,
    minutes_between,
    parse_datetime,
    reset_datetime,
    reset_time_to_hour,
    start_of_day,
)
from .history.history import History
from ..prices import create_price_provider
from .state import Snapshot, JobResult
from .battery import Battery
from .public_charging import TripAndPublicCharging
from .pricing import Pricing
from .planning import Planning
from .charger_meter import METER_STEP, ChargerMeterSource
from .debug import Diagnostics

_LOGGER = logging.getLogger(__name__)

# How long the same notification is suppressed (my_notify always=False)
NOTIFY_SUPPRESS = datetime.timedelta(minutes=60)


class CJPEngine(Planner, Control, ChargingHistory, Distance, Workplan, Loss, Economy, WhatIf, WhatIfSettings, WhatIfNoSolar, WhatIfSolar, Analysis, Energy, Site, Battery, Pricing, Planning, TripAndPublicCharging, ChargerMeterSource, Diagnostics):
    """Holds the Cable Juice Planner state and implements the algorithm."""

    def __init__(self, config: dict, prefix: str, texts: dict[str, str], title: str | None = None) -> None:
        self.config = config
        self.name = prefix  # start of the entity ids (cjp or cjp_<prefix>)
        self.texts = texts  # runtime texts, see formatting.translate
        self.tariff_memory: dict = {}  # the good reads of the price sensors (energidataservice._judge_tariffs): memory only, not stored
        self.title = title or f"Cable Juice Planner ({prefix})"

        self.charger_configured = is_charger_configured(config)
        self.solar_configured = is_solar_configured(config)
        self.powerwall_configured = is_powerwall_configured(config)
        self.ev_configured = is_ev_configured(config)
        self.public_charging_configured = is_public_charging_configured(config)
        self.battery_simulation_enabled = is_battery_simulation_enabled(config)

        charger = config["charger"]
        solar = config["solar"]
        # init() limited the solar amps to the charger maximum
        solar["charging_single_phase_max_amp"] = min(solar["charging_single_phase_max_amp"], charger["charging_max_amp"])
        solar["charging_single_phase_min_amp"] = min(solar["charging_single_phase_min_amp"], charger["charging_max_amp"])
        solar["charging_three_phase_min_amp"] = min(solar["charging_three_phase_min_amp"], charger["charging_max_amp"])
        self.max_watt_charging = (charger["power_voltage"] * charger["charging_phases"]) * charger["charging_max_amp"]
        self.max_kwh_charging = self.max_watt_charging / 1000
        self.solar_charging_trigger_on = self.solar_min_watt()

        try:
            self.price_provider = create_price_provider(config)
        except ValueError as err:
            _LOGGER.error("No price provider configured: %s", err)
            self.price_provider = None

        # databases (persisted)
        self.charging_history_db: dict = {}
        self.power_values_db: dict = {}
        self.solar_available_db: dict = {}
        self.kwh_avg_prices_db: dict = {}
        self.drive_efficiency_db: list = []
        self.km_kwh_efficiency_db: list = []

        # own sensors (state and full attribute dict)
        self.sensor_states: dict[str, Any] = {}
        self.full_charge_99_since: datetime.datetime | None = None
        self.sensor_attrs: dict[str, dict[str, Any]] = {}

        # runtime state (the globals of ev.py)
        # the flag of the drive statistics (history/efficiency.py): saved at the start of a preheating, so its unplug does not
        # save them again. Not persisted: restore_preheat sets it from preheat_info (control/preheat.py)
        self.preheating = False
        # the preheating CJP started or asked to stop: {state: on/stop, departure, started_at, until, defrost} (control/preheat.py)
        self.preheat_info: dict | None = None
        # counts the wake-ups: published as wake_request on the charger action for the charger blueprint. Not persisted
        self.ev_wake_request = 0
        # the departure a preheating was started for when that was the learned one (control/preheat.py). Not persisted
        self._preheat_departure: datetime.datetime | None = None
        self.last_hash_results: dict = {}
        self.grid_price_cache: dict = {"using_offline_prices": False}
        self.sell_price_cache: dict = {"using_offline_prices": False}
        # the restart of a charger that does not charge (control/schedule.is_charging). Not persisted
        self.charging_is_beginning = False  # marked: it gets one more cron interval
        self.restarting_charger = False  # stopped (or disabled) for the restart, started again on a later cron
        self.restarting_charger_count = 0
        self._charger_restart_waiting_since: datetime.datetime | None = None  # first seen ready with a current, not charging
        self._charger_restart_marked_at: datetime.datetime | None = None
        self._charger_restart_stopped_at: datetime.datetime | None = None
        self._charger_restart_started_at: datetime.datetime | None = None
        self._charger_restart_enabled_seen_at: datetime.datetime | None = None  # the enabled entity on again after it
        self._charger_restart_gave_up = False  # after the last restart: none until it charges, is done or is unplugged
        self._charger_restart_rule = ""  # the reason shown while it restarts, or while the plan charges after it gave up
        self._charger_restart_unplug_pending = False  # off/disconnected while the restart had the charger disabled
        # the last known plugged state of the charger (track_charger_plugged); None: never known. Kept in the runtime state
        self.charger_plugged: bool | None = None
        self.current_charging_amps = [0, 0, 0]
        # since when CJP has asked for full current, in memory only (a virtual EV's charging power is measured then)
        self.full_current_since: datetime.datetime | None = None
        self.current_circuit_amps = [0, 0, 0]
        # damping of the solar phase switch (damp_solar_phases), in memory only: the phases of the last solar decision (0:
        # none), since when more have been wanted, and whether the running plan made a solar decision
        self.solar_phases = 0
        self.solar_phases_up_since: datetime.datetime | None = None
        self.solar_phases_decided_at: datetime.datetime | None = None
        self.solar_phases_decided = False
        # waiting before a solar stop and the start after it (solar_stop_hold, solar_start_waiting), in memory only
        self.solar_hold_since: datetime.datetime | None = None
        self.solar_back_since: datetime.datetime | None = None  # surplus again during that wait, since when
        self.solar_stopped_at: datetime.datetime | None = None
        self.solar_start_since: datetime.datetime | None = None
        self.solar_start_checked_at: datetime.datetime | None = None
        self.solar_stop_state_used = False
        # the curtailment test of the solar charging (control/curtailment.py), in memory only: idle / probing / riding /
        # cooldown, since when the car is on its step and which step (W), the cooldown's end, the day's failed tests and
        # their estimated cost (Wh), the steps that bought power (step W -> blocked until), and what this plan did with it
        self.curtail_state = "idle"
        self.curtail_since: datetime.datetime | None = None
        self.curtail_judged: datetime.datetime | None = None  # the end of the last window judged on this step
        self.curtail_good_w: float | None = None  # the highest step of this test that was judged to work
        self.curtail_step_w: float | None = None
        self.curtail_until: datetime.datetime | None = None
        self.curtail_day: datetime.date | None = None
        self.curtail_failures = 0
        self.curtail_no_load = 0  # cars that did not start in a row, for the length of the wait
        self.curtail_wh = 0.0
        self.curtail_blocked: dict[float, datetime.datetime] = {}
        self.curtail_reason: str | None = None
        self.curtail_text = ""
        self.curtail_used = False
        self.curtail_stopped = False
        # the live notification of the charging (control/live_status.py): on the phone, done (none before the next plug-in), and what was sent
        self.live_active = False
        self.live_done = False
        self.live_kind: str | None = None
        self.live_target: float | None = None
        self.live_level: float | None = None
        self.live_departure: datetime.datetime | None = None
        # amps asked for before the site limit (site_limit re-applies them)
        self.requested_charger_amps = [0, 0, 0]
        self.requested_circuit_amps = [0, 0, 0]
        self.site_charging_text = ""
        self.last_charging_rule_text = ""
        self.rule_set_this_run = False
        self.charging_loss_car_begin_kwh = 0.0
        self.charging_loss_car_begin_battery_level = 0.0
        self.charging_loss_charger_begin_kwh = 0.0
        self.charging_loss_charging_completed = False
        self.daily_odometer: dict[str, float] = {}  # ISO date -> odometer at the end of the day
        self.trip_days: set[str] = set()  # ISO dates of the trips seen (engine/workplan.py)
        # a trip whose settings are reset while the car is still on it: {departure, homecoming, left} (control/events.py)
        self.trip_away: dict | None = None
        self.departure_notices: dict[str, str] = {}  # "<kind> <departure>" -> departure ISO of the sent notices (control/readiness.py)
        self.hour_choices = {}  # UTC hour -> "charge" / "no_charge", the hours the user chose (planner/hour_rules.py)
        self.sent_notices: dict[str, str] = {}  # "<notice> <event>" -> ISO time it is forgotten (control/notices.py)
        self.level_watch: dict | None = None  # the anchor of the notice "the level does not move" (control/notices.py), in memory
        self._notice_seen: dict[str, tuple] = {}  # load balancing limit -> (state, first seen), in memory (control/notices.py)
        self._readiness_seen: dict[str, tuple] = {}  # charging check -> (state, first seen) while the plan charges (control/readiness.py)
        self._plug_in_seen: dict[str, tuple] = {}  # the same for the car's limit at plug-in (control/readiness.py)
        # the virtual EV's level counted from the charger meter: {"meter": kWh, "level": %} (history/combine.py)
        self.virtual_charge_anchor: dict | None = None
        self.learned_distances: dict[str, float] = {}  # number key -> learned distance with enough days
        self.charging_loss_db: dict = {"segments": [], "soc_power_segments": [], "backfilled": False}
        self.soc_power_model: dict = {"status": "no_data", "min_sessions": 3, "best_sessions": 0, "bands": []}
        self.economy_db: dict = {"windows": []}
        self.analysis_db: dict = {"drives": [], "departures": [], "planned_days": {}, "price_hours": {}, "price_days": {}}
        self.charging_no_rule_count = 0
        # the charging without a rule was noted for this run of it (it is one event, not one per cron; control/schedule.py)
        self._charging_no_rule_noted = False
        self.error_count = 0
        self.forecast_type = "ema"
        # with the switch auto_forecast_type the type each forecast uses (engine/pricing.get_forecast_type)
        self.consumption_forecast_type = "ema"
        self.drive_forecast_type = "ema"
        self.forecast_type_auto: dict[str, str | None] = {"consumption": None, "drives": None}
        # forecast_state() when the analysis was published (None: not yet)
        self.published_forecast_state: tuple | None = None
        self.public_charging_sessions: list = []
        self.powerwall_charging_text = ""
        self.last_wake_up_datetime = reset_datetime()
        self.last_trip_change_datetime = datetime.datetime.now().replace(microsecond=0)
        self.charging_history_ending_byte_size: int | None = None
        self.overview_history: dict = {}
        self.battery_level_expenses: dict = {}
        self.charging_plan: dict = {}
        self.charge_hours: dict = {}
        self.last_drive_efficiency_data: dict = {}
        self.local_energy_prices: dict = {"solar_kwh_price": {}, "powerwall_kwh_price": {}}
        self.local_energy_prediction_db: dict = {"solar_prediction": {}, "solar_prediction_timestamps": {}}
        self.max_local_energy_available_history: dict = {}
        self.charging_history_last_result: dict = {}
        self.integration_offline_since: dict = {}
        self.notify_history: dict = {}
        self.charger_action = "stop"
        self.charger_enabled = True
        # counts the forced stops (charging without a rule): a new value makes the charger
        # automation send stop again, also when the action already was stop. Not persisted.
        self.charger_stop_request = 0
        # the current the test of the user's charger automation holds on the action sensor for a while (control/charger_test.py),
        # and why a hold ended by itself. Not persisted: a restart is the end of a test.
        self._charger_hold: dict | None = None
        self._charger_abort: str | None = None
        # what was published before the first hold of a test, put back when it ends
        self._charger_saved: dict | None = None
        # when the last test ended: the restart of a charger that does not charge waits as after a new session
        self._charger_test_released_at: datetime.datetime | None = None
        # when the action last went from charge to stop (or the charger was disabled): the
        # charger may still give power for a moment, which isn't charging without a rule
        self.charger_stopped_at: datetime.datetime | None = None
        self.charger_mode = "normal"
        # anchor of the simulated battery level (engine/battery.py), not persisted
        self.battery_simulation: dict = {}
        self.reset_current_charging_session()

        # per job
        self._snap: Snapshot | None = None
        self._out: JobResult | None = None
        self._history: History | None = None
        self._dirty: set[str] = set()
        self._job_cache: dict[str, Any] = {}
        self._changed_sensors: set[str] = set()

    # ------------------------------------------------------------------ #
    # Jobs
    # ------------------------------------------------------------------ #

    def run_job(self, snapshot: Snapshot, func: Callable, *args, **kwargs) -> JobResult:
        """Run func with snapshot as input. Called in the (single) worker thread."""
        started = time.perf_counter()
        self._snap = snapshot
        self._out = result = JobResult(worker_thread=threading.current_thread().name)
        self._history = History(snapshot.buffers, snapshot.statistics, snapshot.units, snapshot.tz, snapshot.now)
        self._dirty = set(self._unsaved)
        self._job_cache = {}
        self._changed_sensors = set()
        if self.price_provider is not None:
            self.price_provider.set_now(snapshot.now, snapshot.tz)
            if snapshot.compare_prices:
                self._prices_before = self._copy_price_maps()  # before the new snapshot: price_update compares with these
            if snapshot.price_data is not None and not snapshot.price_trial:
                self.price_provider.set_snapshot(snapshot.price_data)
        try:
            # the change of the kWh meter is committed before the job reads the meter (its first use may be a virtual level or a
            # virtual charge measurement); not before the runtime record is loaded (startup), which would replace it
            if self.charger_meter_loaded:
                # a failure here books nothing (charger_meter.py), and the plan and the load balancing still run
                self.run_step(METER_STEP, self.sync_charger_meter_source)
                self.run_step("comparing the charger with the car on it", self.sync_charger_presence)
                self.run_step("booking the sessions that wait for a price or a power", self.retry_unbooked_sessions)  # (no plan waits for it)
            if snapshot.solar_source is not None:
                self.set_attr("current_charging_rule", "solar_check", self.solar_check())
            result.value = func(*args, **kwargs)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Cable Juice Planner job %s failed", getattr(func, "__name__", func))
            result.error = err
        finally:
            # neither of these may take the job's decision with it (control/fail_safe.py)
            self.run_step("noting an offered charge", self.note_charging_offered)  # (control/connection_kwh.py)
            for key in self._changed_sensors:
                result.states[key] = self.sensor_states.get(key)
                result.attributes[key] = dict(self.sensor_attrs.get(key, {}))
            self._save_databases(result)
            self._snap = self._out = self._history = None
        result.duration = time.perf_counter() - started
        return result

    _unsaved: frozenset[str] = frozenset()  # the databases that could not be saved: every job starts with them

    def _save_databases(self, result: JobResult) -> None:
        """Each by itself: one that fails is saved by the next job, and the others now."""
        self._unsaved = self._encode_databases(self._dirty, result.db_saves)
        self._given |= frozenset(result.db_saves)

    def _encode_databases(self, names, encoded: dict[str, Any]) -> frozenset[str]:
        """Put the databases as they are saved in encoded. Returns the ones that failed."""

        def save(name: str) -> None:
            encoded[name] = encode(self._databases(name)[name])

        return frozenset(name for name in names if not self.run_step(f"saving the database {name}", partial(save, name)))

    @property
    def has_unsaved(self) -> bool:
        return bool(self._unsaved)

    _given: frozenset[str] = frozenset()  # the databases the jobs gave to be saved, until the coordinator begins with it

    def saves_taken(self) -> None:
        """They are being saved (what fails comes back with save_again). A job whose result is thrown away never comes to it."""
        self._given = frozenset()

    def unsaved_databases(self) -> dict[str, Any]:
        """The databases that could not be saved, and the ones of a job whose result was thrown away, for the unload: no job comes after it."""
        encoded: dict[str, Any] = {}
        self._unsaved, self._given = self._encode_databases(self._unsaved | self._given, encoded), frozenset()
        return encoded

    def save_again(self, name: str) -> None:
        """The file could not be written (coordinator.py): the next job saves it as it is then."""
        self._unsaved = self._unsaved | {name}

    def _databases(self, only: str | None = None) -> dict[str, Any]:
        """The databases as they are saved; only: the runtime record is made when it is that one (or all are asked for)."""
        return {
            "charging_history": self.charging_history_db,
            "power_values": {**self.power_values_db, "version": 1.0} if self.power_values_db else {},
            "solar_available": {**self.solar_available_db, "version": 2.0} if self.solar_available_db else {},
            "kwh_avg_prices": {**self.kwh_avg_prices_db, "version": 2.0} if self.kwh_avg_prices_db else {},
            "drive_efficiency": self.drive_efficiency_db,
            "km_kwh_efficiency": self.km_kwh_efficiency_db,
            "runtime": self._runtime_state() if only in (None, "runtime") else None,
            "charging_loss": self.charging_loss_db,
            "economy": self.economy_db,
            "analysis": self.analysis_db,
        }

    def mark_dirty(self, name: str) -> None:
        self._dirty.add(name)

    def _runtime_state(self) -> dict:
        """State the PyScript version kept in helpers and sensor attributes."""
        keep = ("drive_efficiency_last_battery_level", "drive_efficiency_last_odometer", "kwh_charged_by_solar", "last_full_charge")
        return {
            "sensors": {key: self.sensor_states.get(key) for key in keep if self.sensor_states.get(key) is not None},
            "last_battery_level_attributes": dict(self.sensor_attrs.get("drive_efficiency_last_battery_level", {})),
            "full_charge_99_since": self.full_charge_99_since,
            "public_charging_session": self.public_charging_sessions,
            "public_charging_session_done": self.sensor_states.get("public_charging_session_done"),
            "charging_loss": self.config["charger"]["charging_loss"],
            "daily_odometer": dict(self.daily_odometer),
            "trip_days": sorted(self.trip_days),
            "trip_away": dict(self.trip_away) if self.trip_away else None,
            "departure_notices": dict(self.departure_notices),
            "sent_notices": dict(self.sent_notices),
            "virtual_charge_anchor": dict(self.virtual_charge_anchor) if self.virtual_charge_anchor else None,
            "charger_meter": self.charger_meter_state(),
            "charger_meter_unit": self.charger_meter_unit_state(),
            "charger_meter_raw": self.charger_meter_raw_state(),
            "charger_plugged": self.charger_plugged,
            "charger_was_away": self.charger_was_away,
            "connection_kwh": self.connection_kwh_state(),
            "blocks_ledger": dict(self.blocks_ledger) if self.blocks_ledger else None,
            "charge_breaks": self.charge_breaks_state(),
            "charge_cable_in": self.charge_cable_in,
            "charge_left": self.charge_left,
            "unbooked_sessions": self.unbooked_sessions_state(),
            "curtailment": self.curtailment_runtime(),
            "hour_choices": self.hour_choices_state(),
            "live_status": self.live_status_runtime(),
            "preheat": dict(self.preheat_info) if self.preheat_info else None,
            "charging_loss_measurement": {
                "car_begin_battery_level": self.charging_loss_car_begin_battery_level,
                "car_begin_kwh": self.charging_loss_car_begin_kwh,
                "charger_begin_kwh": self.charging_loss_charger_begin_kwh,
                "charging_completed": self.charging_loss_charging_completed,
            },
        }

    # ------------------------------------------------------------------ #
    # Snapshot access
    # ------------------------------------------------------------------ #

    def t(self, key: str, default: str | None = None, **fmt) -> str:
        return translate(self.texts, key, default, **fmt)

    def now(self) -> datetime.datetime:
        return self._snap.now if self._snap else datetime.datetime.now().replace(microsecond=0)

    def current_hour(self) -> datetime.datetime:
        return reset_time_to_hour(self.now())

    @property
    def history(self) -> History:
        return self._history

    def entity_exists(self, entity_id) -> bool:
        return bool(entity_id) and self._snap is not None and entity_id in self._snap.states

    def get_state(self, entity_id=None, try_history=True, float_type=False, error_state="unknown"):
        """hass_manager.get_state for a configured Home Assistant entity."""
        if entity_id == "":
            return error_state
        output = None
        try:
            if entity_id is None or "." not in entity_id:
                raise ValueError(f"Invalid entity_id: {entity_id}")
            if not self.entity_exists(entity_id):
                raise KeyError(f"Entity not found in Home Assistant: {entity_id}")
            output = self._snap.states[entity_id]
            if try_history and output in ENTITY_UNAVAILABLE_STATES:
                output = self.history.get_last_value(entity_id, float_type=float_type, error_state=error_state)
            if float_type:
                output = float(output) if output not in ENTITY_UNAVAILABLE_STATES else error_state
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Can't get state for %s, output is %s: %s", entity_id, output, err)
            return error_state
        return output

    def get_attr(self, entity_id=None, attr=None, error_state="unknown"):
        try:
            if not self.entity_exists(entity_id):
                raise KeyError(f"Entity not found: {entity_id}")
            attributes = self._snap.attributes.get(entity_id) or {}
            return dict(attributes) if attr is None else attributes[attr]
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Can't get attribute for %s['%s']: %s", entity_id, attr, err)
            return error_state

    def own_entity_id(self, platform: str, key: str) -> str:
        return f"{platform}.{self.name}_{key}"

    def get_integration(self, entity_id):
        return self._snap.platforms.get(entity_id) if self._snap and entity_id else None

    # settings (the former input_* helpers) ----------------------------- #

    def has_setting(self, key: str) -> bool:
        return self._snap is not None and key in self._snap.settings

    def setting(self, key: str, error_state=None):
        """Raw setting value: bool, float, str, datetime.time or datetime (None = not set)."""
        if not self.has_setting(key):
            return error_state
        return self._snap.settings[key]

    def switch_state(self, key: str, error_state="unknown") -> str:
        """'on'/'off' like get_state(input_boolean....)."""
        if not self.has_setting(key):
            return error_state
        return "on" if self._snap.settings[key] else "off"

    def number_state(self, key: str, error_state=None):
        value = float_or_none(self.setting(key))
        return error_state if value is None else value

    def datetime_state(self, key: str, error_state=None):
        """input_datetime value; None (not set) is the old 1900-01-01 00:00."""
        if not self.has_setting(key):
            return error_state
        value = self._snap.settings[key]
        if value is None:
            return reset_datetime()
        if isinstance(value, str):
            return parse_datetime(value)
        return value

    def set_setting(self, key: str, value) -> None:
        """Change a setting entity (published and fired as a state change by the coordinator)."""
        if self._snap is None:
            return
        if isinstance(value, datetime.datetime) and value == reset_datetime():
            value = None
        self._snap.settings[key] = value
        self._out.settings[key] = value

    def set_setting_limit(self, key: str, maximum: float) -> None:
        if self._out is not None:
            self._out.setting_limits[key] = {"max": maximum}

    # own sensors ------------------------------------------------------- #

    def set_state(self, key: str, value) -> None:
        self.sensor_states[key] = value
        self._changed_sensors.add(key)

    def own_state(self, key: str, float_type=False, error_state="unknown"):
        value = self.sensor_states.get(key)
        if value in ENTITY_UNAVAILABLE_STATES:
            return error_state
        if float_type:
            try:
                return float(value)
            except (TypeError, ValueError):
                return error_state
        return value

    def set_attr(self, key: str, attr: str, value) -> None:
        self.sensor_attrs.setdefault(key, {})[attr] = value
        self._changed_sensors.add(key)

    def del_attr(self, key: str, attr: str) -> None:
        if attr in self.sensor_attrs.get(key, {}):
            del self.sensor_attrs[key][attr]
            self._changed_sensors.add(key)

    def own_attr(self, key: str, attr: str | None = None, error_state="unknown"):
        attributes = self.sensor_attrs.get(key)
        if attributes is None:
            return error_state
        if attr is None:
            return dict(attributes)
        return attributes.get(attr, error_state)

    # notifications / events -------------------------------------------- #

    def persistent_notification(self, message: str, title: str = "", notification_id: str | None = None) -> None:
        if self._out is not None:
            self._out.notifications.append((message, title, notification_id or f"{self.name}_notification"))

    def my_notify(self, message="", title="", data=None, admin_only=False, always=False, persistent_notification=False, persistent_notification_id=None) -> None:
        """mynotify.my_notify: notify the configured notify services (deduplicated for an hour)."""
        now = self.now()
        self.notify_history = {until: text for until, text in self.notify_history.items() if until > now}
        key = f"{title} {message}"
        if key in self.notify_history.values() and not always:
            if not self.is_shadow:
                _LOGGER.warning("Notify message not send, because its already been send in the last hour: '%s'", key)
            return
        if self._out is not None:
            self._out.mobile_notifications.append({"message": message, "title": title, "data": dict(data or {})})
        if persistent_notification:
            self.persistent_notification(message, title, persistent_notification_id)
        self.notify_history[now + NOTIFY_SUPPRESS] = key

    def fire_ev_request(self, request: str, **data) -> None:
        if self.charger_guest():
            return  # the car is not the one on the charger: nothing is asked of it
        if self._out is not None:
            if not self.is_shadow:
                _LOGGER.info("EV request: %s %s", request, data or "")
            self._out.events.append((request, data))
            if request == "wake_up":
                # the charger blueprint wakes the car when this counts up (0 again after a restart)
                self.ev_wake_request += 1
                self.set_attr("charger_action", "wake_request", self.ev_wake_request)

    # ------------------------------------------------------------------ #
    # Sun
    # ------------------------------------------------------------------ #

    def get_sun_events(self, dt: datetime.datetime | None = None) -> dict:
        """hass_manager.get_sun_events: naive local dawn/sunrise/noon/sunset/midnight."""
        dt = dt or self.now()
        cache = self._job_cache.setdefault("sun_events", {})
        if dt.date() in cache:
            return cache[dt.date()]
        output = {"dawn": None, "sunrise": None, "noon": None, "sunset": None, "midnight": None}
        try:
            tz = self._snap.tz
            output = {
                name: getattr(astral.sun, name)(self._snap.astral, dt).astimezone(tz).replace(tzinfo=None)
                for name in output
            }
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Can't get sun events: %s", err)
        cache[dt.date()] = output
        return output

    def is_day(self, timestamp: datetime.datetime | None = None) -> bool:
        """mytime.is_day: sunrise <= timestamp <= sunset, all in Home Assistant's time zone.

        (The PyScript version compared the UTC sun events with the local timestamp, which was
        1-2 hours off in Denmark and further off elsewhere.)
        """
        if not timestamp:
            timestamp = self.now()
        cache = self._job_cache.setdefault("utc_sun", {})
        date = timestamp.date()
        if date not in cache:
            events = []
            for name in ("sunrise", "sunset"):
                try:
                    value = getattr(astral.sun, name)(self._snap.astral, date, tzinfo=self._snap.tz)
                except ValueError:
                    value = None
                events.append(value.replace(tzinfo=None) if value else None)
            cache[date] = events
        sunrise, sunset = cache[date]
        if not sunrise or not sunset:
            raise ValueError(f"Could find sunrise or sunset: timestamp: {timestamp} sunrise:{sunrise}, sunset:{sunset}")
        return sunrise <= timestamp.replace(tzinfo=None) <= sunset

    # ------------------------------------------------------------------ #
    # Configuration
    # ------------------------------------------------------------------ #

    def is_charger_configured(self) -> bool:
        return self.charger_configured

    def is_solar_configured(self) -> bool:
        return self.solar_configured

    def is_powerwall_configured(self) -> bool:
        return self.powerwall_configured

    def is_ev_configured(self) -> bool:
        return self.ev_configured

    @staticmethod
    def is_entity_configured(entity) -> bool:
        if isinstance(entity, str):
            return entity.strip() != ""
        if isinstance(entity, list):
            return len(entity) > 0
        _LOGGER.warning("Invalid entity type: entity %s %s", entity, type(entity))
        return False

    def is_entity_available(self, entity):
        """Available check that warns once an integration has been offline for 30 minutes."""
        if not self.is_entity_configured(entity):
            return None
        integration = self.get_integration(entity)
        entity_state = str(self.get_state(entity, error_state="unknown"))
        if entity_state not in ENTITY_UNAVAILABLE_STATES:
            if integration is not None and integration in self.integration_offline_since:
                del self.integration_offline_since[integration]
                _LOGGER.warning("Removing %s from offline timestamp", integration)
            return True
        _LOGGER.warning("Entity %s not available: Entity state is %s", entity, entity_state)
        if integration is not None:
            if integration not in self.integration_offline_since:
                self.integration_offline_since[integration] = self.now()
                _LOGGER.warning("Adding %s to offline timestamp", integration)
            if minutes_between(self.integration_offline_since[integration], self.now()) > 30:
                fmt = {"entity": entity, "timestamp": self.integration_offline_since[integration]}
                self.persistent_notification(
                    f"⛔{self.t('ui.entity_unavailable.message', **fmt)}\n\n{self.t('ui.entity_unavailable.restart_integration')}",
                    title=f"{self.title} {self.t('ui.entity_unavailable.title')}",
                    notification_id=f"{self.name}_is_entity_available_{entity}",
                )
        return False

    @staticmethod
    def is_powerwall_charging(charge_watt=0.0) -> bool:
        if not isinstance(charge_watt, (int, float)):
            _LOGGER.error("Invalid discharge_watt value: %s", charge_watt)
            return False
        return charge_watt > POWERWALL_CHARGING_TRIGGER

    @staticmethod
    def is_powerwall_discharging(discharge_watt=0.0) -> bool:
        if not isinstance(discharge_watt, (int, float)):
            _LOGGER.error("Invalid discharge_watt value: %s", discharge_watt)
            return False
        return discharge_watt > POWERWALL_DISCHARGING_TRIGGER

    @staticmethod
    def is_solar_production_available(watt=0.0) -> bool:
        if not isinstance(watt, (int, float)):
            _LOGGER.error("Invalid watt value: %s", watt)
            return False
        return watt > SOLAR_PRODUCTION_TRIGGER

    def configured_entity_ids(self) -> list[str]:
        entity_ids = []
        for value in self.config.values():
            if not isinstance(value, dict) or "entity_ids" not in value:
                continue
            for entity in value["entity_ids"].values():
                if isinstance(entity, list):
                    entity_ids.extend(entity)
                else:
                    entity_ids.append(entity)
        return entity_ids

    def get_all_unavailable_entities(self) -> list[str]:
        return [e for e in self.configured_entity_ids() if self.is_entity_configured(e) and not self.is_entity_available(e)]

    # ------------------------------------------------------------------ #
    # Charging rule
    # ------------------------------------------------------------------ #

    def set_charging_rule(self, text: str = "", fresh: bool = True) -> None:
        if not text.startswith("🧪") and getattr(self, "_charger_hold", None) is not None and self.charger_hold_active():
            # the test of the charger automation holds the charger: its rule stays (other jobs, e.g. a notification that
            # checks whether the car is ready, would replace it). The plan's rule comes back when the test ends; a hold
            # that ran out is dropped here first (charger_hold_active), so the newer text then wins
            return
        self.rule_set_this_run = self.rule_set_this_run or fresh
        self.last_charging_rule_text = text
        extra = f"\n🚧{self.powerwall_charging_text}" if self.powerwall_charging_text else ""
        if self.site_charging_text:
            extra += f"\n🚧{self.site_charging_text}"
        self.set_state("current_charging_rule", format_charging_rule(text, extra))

    # ------------------------------------------------------------------ #
    # Settings (ev.py get_* functions)
    # ------------------------------------------------------------------ #

    def _number_or_config(self, key: str, path: tuple[str, str], what: str) -> float:
        value = self.number_state(key)
        if value is None:
            fallback = self.config[path[0]][path[1]]
            _LOGGER.warning("Cant get %s, using config data %s", what, fallback)
            return fallback
        return float(value)

    def get_entity_daily_distance(self, day_text=None, date=None, ignore_realistic_estimated_range=False, day_off=False):
        """The distance of a day. Without a day: the typical daily distance (the charge limit). With a day: its work plan
        distance, or, as a day without work (day_off, its workday switch off, or no distance entered), the typical daily
        distance entered, with learning on raised to the learned distance of that weekday. With the switch Driving on days
        off turned off the typical daily distance counts nowhere (user decision): 0 without a day and on a day without work,
        and a work day with no distance entered has only its own learned distance."""
        try:
            key, weekday_key = "typical_daily_distance", None
            driving = self.offday_driving_enabled()
            if day_text is None and date is None:
                if not driving:
                    return 0.0
                distance = float(self.number_state(key))
            else:
                day_text = day_text if day_text in WEEKDAYS else day_of_week_text(self.now() if date is None else date)
                workday = self.switch_state(f"workday_{day_text}", error_state="off")
                distance = float(self.number_state(f"workday_distance_needed_{day_text}", error_state=0.0))
                without_work = day_off or workday == "off"
                if without_work and not driving:
                    return 0.0
                if driving and (without_work or distance == 0.0):
                    distance = float(self.number_state(key))
                    weekday_key = f"workday_distance_needed_{day_text}"
                else:
                    key = f"workday_distance_needed_{day_text}"
            distance = self.with_learned_distance(key, distance, weekday_key)
            if self.is_ev_configured() and not ignore_realistic_estimated_range:
                estimated_range_attr = self.own_attr("estimated_range", error_state={})
                if "total" in estimated_range_attr and float(estimated_range_attr["total"]) > 0.0:
                    estimated_range_per_percent = float(estimated_range_attr["total"]) / 100
                    daily_available_battery_level = self.get_max_recommended_charge_limit_battery_level() - self.get_min_daily_battery_level()
                    distance = min(daily_available_battery_level * estimated_range_per_percent, distance)
            return distance
        except Exception as err:  # noqa: BLE001
            fallback = self.config["ev_car"]["typical_daily_distance_non_working_day"]
            _LOGGER.warning("Cant get daily distance, using config data %s: %s", fallback, err)
            return fallback

    def charger_guest(self) -> bool:
        """A guest's car is plugged in on this car's charger (see Snapshot.charger_guest)."""
        return bool(self._snap is not None and self._snap.charger_guest)

    def charging_method(self) -> str:
        """The charging method (charging_method select), the default one when it is missing or not one of the methods.
        With a guest on the charger it is Do not charge: only what the user turns on by hand charges."""
        if self.charger_guest():
            return CHARGING_METHOD_OFF
        method = self._snap.settings.get("charging_method") if self._snap is not None else None
        return method if method in CHARGING_METHODS else DEFAULT_CHARGING_METHOD

    def fill_up_charging_enabled(self):
        """Optimal weekly charging (the charging method)."""
        return True if self.charging_method() == CHARGING_METHOD_WEEKLY else None

    def smart_charging_enabled(self):
        return True if self.charging_method() == CHARGING_METHOD_SMART else None

    def plan_disabled(self) -> bool:
        """Always charge and Do not charge: the plan books no hours and sends no notification about a departure."""
        return self.charging_method() not in PLANNING_METHODS

    def cheap_grid_charging_enabled(self):
        return True if self.switch_state("cheap_grid_charging") == "on" else None

    def workplan_charging_enabled(self):
        return True if self.switch_state("workplan_charging") == "on" else None

    def offday_driving_enabled(self):
        """The switch Driving on days off, on unless it is turned off."""
        return None if self.switch_state("offday_driving", error_state="on") == "off" else True

    def solar_charging_enabled(self):
        return True if self.is_solar_configured() and self.switch_state("solar_charging") == "on" else None

    def manual_charging_enabled(self):
        return True if self.switch_state("allow_manual_charging_now") == "on" else None

    def manual_charging_solar_enabled(self):
        return True if self.switch_state("allow_manual_charging_solar") == "on" else None

    def is_calculating_charging_loss(self) -> bool:
        if self.charger_guest():
            return False  # a guest's charge says nothing about this car's loss
        return self.switch_state("calculate_charging_loss", error_state="off") == "on"

    def no_planned_charging_rules(self) -> bool:
        """No rule that books hours in the charging plan is on (see charges_outside_the_plan() for the others). Always charge
        and Do not charge count as rules here and book nothing: the comparison never reaches them (OTHER_METHOD)."""
        return not (
            self.is_trip_planned()
            or self.workplan_charging_enabled()
            or self.charging_method() != DEFAULT_CHARGING_METHOD  # smart and weekly are rules
            # the default method charges for the distance of the days without work, per weekday (all 0: no rule of its own)
            or any(self.get_entity_daily_distance(day_text=day, day_off=True) > 0.0 for day in WEEKDAYS)
            or self.cheap_grid_charging_enabled()
            or self.number_state("full_charge_recommended", error_state=0.0) > 0.0
        )

    def charges_outside_the_plan(self) -> bool:
        """A rule is on that only acts while charging and books no hours in the plan: solar surplus, forced charging below the
        daily target, manual charging, the loss measurement."""
        return bool(
            self.solar_charging_enabled()
            or self.switch_state("forced_charging_daily_battery_level", error_state="off") == "on"
            or self.is_calculating_charging_loss()
            or self.manual_charging_enabled()
            or self.manual_charging_solar_enabled()
        )

    def no_charging_modes_active(self) -> bool:
        """No charging rule at all is on: nothing is charged."""
        if self.charging_method() == CHARGING_METHOD_OFF:
            # Do not charge: no rule counts; only what the user starts by hand (manual charging, the loss measurement)
            return not (self.manual_charging_enabled() or self.manual_charging_solar_enabled() or self.is_calculating_charging_loss())
        return self.no_planned_charging_rules() and not self.charges_outside_the_plan()

    # ------------------------------------------------------------------ #
    # Battery math
    # ------------------------------------------------------------------ #

    def is_ev_home(self) -> bool:
        current_location = "home"
        try:
            location_entity = self.config["ev_car"]["entity_ids"]["location_entity_id"]
            if self.is_entity_configured(location_entity):
                current_location = self.get_state(location_entity, error_state="home")
            else:
                # no location: home while the charger status or the charger cable shows the car connected,
                # or did so within the last 15 minutes (just unplugged)
                now = self.now()
                charger = self.config["charger"]["entity_ids"]
                sources = (
                    # completed counts too: a car that finished charging hours ago is unplugged from completed
                    (charger["status_entity_id"], CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_PLUGGED_UNKNOWN_STATUS, CHARGER_NOT_READY_STATUS),
                    (charger["cable_connected_entity_id"], EV_PLUGGED_STATES, EV_UNPLUGGED_STATES),
                )
                configured = False
                for entity_id, connected_states, disconnected_states in sources:
                    if not self.is_entity_configured(entity_id):
                        continue
                    configured = True
                    state = self.get_state(entity_id, error_state="unknown")
                    if state in ENTITY_UNAVAILABLE_STATES:
                        continue
                    if state not in disconnected_states:
                        break
                    values = self.history.get_values(entity_id, now - datetime.timedelta(minutes=15), now, include_timestamps=False, error_state=[connected_states[0]])
                    if any(value in connected_states for value in values):
                        break
                else:
                    if configured:
                        current_location = "away"
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Error getting current location: %s", err)
            current_location = "home"
        return normalize_state(current_location) == "home"

    # ------------------------------------------------------------------ #
    # Prices
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Skip unchanged plans
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Static entities
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Debug info
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Convenience for the parts
    # ------------------------------------------------------------------ #

    def start_of_day(self, date=None) -> datetime.datetime:
        return start_of_day(date or self.now())

    def end_of_day(self, date=None) -> datetime.datetime:
        return end_of_day(date or self.now())

    def time_plus_days(self, days: int) -> datetime.datetime:
        return self.now() + datetime.timedelta(days=days)

    @staticmethod
    def default_number(key: str) -> float:
        return float(NUMBER_SETTINGS[key]["default"])
