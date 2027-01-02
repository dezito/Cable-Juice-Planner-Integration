"""Event loop side of Cable Juice Planner.

The coordinator only does light work on the event loop: it collects a plain
:class:`Snapshot` of Home Assistant data, sends the calculation to the worker thread of
the config entry and publishes the result. All heavy work (planning, history,
predictions, markdown) runs in the worker.

The integration does not send commands to the charger or the car. The decisions are
published as action entities (see engine/control) for the user's own automations.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from logging.handlers import QueueHandler, QueueListener
from typing import Any, Callable

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from ..charger_unit import async_forget_unplugged_car, current_charger_id
from ..const import (
    CHARGER_PHASE_SENSORS,
    CONF_CAR_NAME,
    CONF_CHARGER_NUMBER,
    CONF_CHARGERS,
    CONF_ENTITY_PREFIX,
    DOMAIN,
    HISTORY_BUFFER_HOURS,
    HISTORY_LONG_BUFFER_HOURS,
    HISTORY_SHORT_BUFFER_HOURS,
    SIGNAL_UPDATE,
    build_config,
    default_options,
    instance_title,
    is_ev_configured,
    is_solar_configured,
    normalize_prefix,
    object_prefix,
)
from ..management.debug_export import DebugRecorder
from ..management.health_checks import HealthWatcher
from ..engine import CJPEngine, JobResult, Snapshot
from ..prices import CombinedPriceProvider
from ..utils.chargers import lower_priority_charger_power_entities, own_meter_chargers_ahead
from ..utils.formatting import translate
from ..utils.helpers import float_or_none, unique_entity_ids
from ..management.storage import CJPStorage
from .data import CoordinatorData
from .events import CoordinatorEvents
from .history_import import CoordinatorHistoryImport
from .lifecycle import CoordinatorLifecycle
from .problems import CoordinatorProblems
from .refresh import CoordinatorRefresh
from .refresh_economy import CoordinatorRefreshEconomy
from .refresh_loss import CoordinatorRefreshLoss
from .status_states import CoordinatorStatusStates
from .charger_test import CoordinatorChargerTest
from .what_if import CoordinatorWhatIf
from .wh_repair import CoordinatorWhRepair

_LOGGER = logging.getLogger(__name__)

CIRCUIT_ATTRIBUTES = tuple(f"circuit_phase_{i}_amps" for i in (1, 2, 3))


def _whole_amps(value: Any) -> int:
    """The published amps of a phase; what is no number is no current."""
    amps = float_or_none(value)
    return int(amps) if amps is not None and math.isfinite(amps) else 0


class CJPCoordinator(CoordinatorLifecycle, CoordinatorEvents, CoordinatorData, CoordinatorRefresh, CoordinatorRefreshEconomy, CoordinatorRefreshLoss, CoordinatorWhatIf, CoordinatorChargerTest, CoordinatorStatusStates, CoordinatorHistoryImport, CoordinatorProblems, CoordinatorWhRepair):
    """Owns the engine, the worker thread and all scheduling for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.prefix: str = normalize_prefix(entry.data.get(CONF_ENTITY_PREFIX))
        self.object_prefix: str = object_prefix(self.prefix)
        self.car_name: str = (entry.data.get(CONF_CAR_NAME) or "").strip()
        self.config = build_config({**default_options(), **entry.options})
        self.ev_configured = is_ev_configured(self.config)
        self.solar_configured = is_solar_configured(self.config)
        self.texts: dict[str, str] = {}
        self.entity_names: dict[str, str] = {}  # '<platform>.<key>' -> name, loaded in async_setup
        self.engine: CJPEngine | None = None
        self.storage = CJPStorage(hass, entry.entry_id)

        self.data: dict[str, Any] = {}
        self.attributes: dict[str, dict[str, Any]] = {}
        self.settings: dict[str, Any] = {}
        # platform.key -> state from an imported backup, used by the entities instead of their last state
        self.restore_settings: dict[str, str] = {}
        self.setting_limits: dict[str, dict[str, float]] = {}
        self.started = False
        self._unloaded = False  # async_unload has begun: its worker is shut down, so a job that was waiting can not be run
        self._init_history_import()
        self._init_problems()
        self.ignore_next_update = False
        # the repairs of the health checks (management/health_checks/), set up in async_setup (lifecycle)
        self.health_watcher: HealthWatcher | None = None

        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{self.object_prefix}_worker")
        # the What-if replay (Smart and charging at once over a period) runs on a thread of its own, so the worker above,
        # which the charger control and the load balancing run on, is never held up by it
        self._what_if_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"{self.object_prefix}_what_if")
        self._what_if_cancel = threading.Event()
        self._what_if_closed = False  # unloaded: no job can be run any more
        self._what_if_progress_at = 0.0
        self._job_lock = asyncio.Lock()
        self._unsubs: list[Callable[[], None]] = []
        self._started_unsub: Callable[[], None] | None = None
        self._settings_debounce: Callable[[], None] | None = None
        self._charging_loss_timeout: Callable[[], None] | None = None
        self._charging_loss_lock = asyncio.Lock()  # the history is read by one task at a time
        self._public_cost_task: asyncio.Task | None = None
        self._tasks: set[asyncio.Task] = set()
        self._init_charger_test()
        self._init_status_states()

        self._buffers: dict[str, list[tuple[float, str]]] = {}
        self._retention: dict[str, float] = {}
        self._statistics: dict[str, list[tuple[float, float | None]]] = {}
        self._statistics_refreshed = 0.0
        self._statistics_hour: datetime.datetime | None = None
        self._platforms: dict[str, str | None] = {}
        # why the last read of a Forecast.Solar / Helios Forecast forecast gave no rows (None: it gave rows), logged once
        self._solar_forecast_problem: str | None = None
        self._log_listener: QueueListener | None = None
        self._log_handler: QueueHandler | None = None
        self.last_job: dict[str, Any] = {}
        self._save_failed: set[str] = set()  # the databases whose file could not be written: logged once
        # last jobs and snapshots for the debug export (management/debug_export/)
        self.debug = DebugRecorder()

        # The ignored consumption: the sensors the user listed plus (unless switched off) the chargers of the cars with a
        # lower priority, once each. This car's own charger is subtracted on its own, so it is never added. The engine
        # reads this list.
        listed = unique_entity_ids(self.config["home"]["entity_ids"]["ignore_consumption_from_entity_ids"])
        self.lower_priority_chargers: list[str] = self._lower_priority_chargers() if self.config["home"]["ignore_cjp_chargers"] else []
        # not required to exist or be available at start: a car that is not set up yet must not hold this one up
        self.auto_ignored_entities = [entity_id for entity_id in self.lower_priority_chargers if entity_id not in listed]
        self.config["home"]["entity_ids"]["ignore_consumption_from_entity_ids"] = [*listed, *self.auto_ignored_entities]
        # every other car's charger, whatever its priority, whether it was added or listed and whether it is on its own
        # meter: these are checked for a hung reading
        self.config["home"]["charger_entity_ids"] = self._all_other_chargers()
        # the chargers on their own meter of the cars ahead of this one (or with the same priority): the house sensor does
        # not include them, so they are added to it (power sensor -> its most in W, counted while it has no number). Always,
        # also with ignore_cjp_chargers off: that switch only decides about the cars behind. Not required at start either.
        self.added_chargers: dict[str, float] = self._own_meter_chargers_ahead()
        self.config["home"]["added_consumption"] = dict(self.added_chargers)
        self._chargers_reload_scheduled = False

        charger = self.config["charger"]["entity_ids"]
        ev = self.config["ev_car"]["entity_ids"]
        home = self.config["home"]["entity_ids"]
        solar = self.config["solar"]["entity_ids"]
        self.price_entities = sorted({e for e in self.config["prices"]["entity_ids"].values() if e})
        self.power_entities = sorted({
            e for e in (
                home["power_consumption_entity_id"],
                home["powerwall_watt_flow_entity_id"],
                solar["production_entity_id"],
                charger["charger_power_entity_id"],
                *(home["ignore_consumption_from_entity_ids"] or []),
                *self.added_chargers,
            ) if e
        })
        own_battery_level = f"number.{self.object_prefix}_battery_level"
        self.long_entities = sorted({e for e in (charger["status_entity_id"], ev["usable_battery_level_entity_id"] if self.ev_configured else own_battery_level) if e})
        entities: set[str] = set()
        for section in self.config.values():
            if isinstance(section, dict) and "entity_ids" in section:
                for value in section["entity_ids"].values():
                    entities.update(value if isinstance(value, list) else [value])
        # what the user configured: it must exist and be available before the planner starts
        self.configured_entities = sorted((entities - set(self.price_entities)) - {""} - set(self.auto_ignored_entities))
        # the states and units of the snapshot also cover the chargers of the other cars (read in the right unit)
        self.snapshot_entities = sorted({*self.configured_entities, *self.auto_ignored_entities, *self.added_chargers})
        self.buffered_entities = sorted(set(self.snapshot_entities) | set(self.long_entities))
        for entity_id in self.buffered_entities:
            if entity_id in self.long_entities:
                self._retention[entity_id] = HISTORY_LONG_BUFFER_HOURS
            elif entity_id in self.power_entities:
                self._retention[entity_id] = HISTORY_BUFFER_HOURS
            else:
                self._retention[entity_id] = HISTORY_SHORT_BUFFER_HOURS

    # ------------------------------------------------------------------ #
    # Basics
    # ------------------------------------------------------------------ #

    @property
    def legacy_prefix(self) -> str | None:
        """Prefix of the PyScript installation chosen for import in the config flow."""
        return self.entry.data.get("legacy_prefix")

    @property
    def price_provider(self) -> CombinedPriceProvider | None:
        """The engine's price provider: everything about prices (entities, snapshot, history)."""
        return self.engine.price_provider if self.engine is not None else None

    @property
    def signal(self) -> str:
        return SIGNAL_UPDATE.format(entry_id=self.entry.entry_id)

    def t(self, key: str, default: str | None = None, **fmt) -> str:
        return translate(self.texts, key, default, **fmt)

    @property
    def distance_unit(self) -> str:
        """km or mi: the unit system of Home Assistant, the car's distance sensors are shown in it."""
        return str(self.hass.config.units.length_unit)

    @property
    def title(self) -> str:
        return instance_title(self.prefix, self.car_name)

    # ------------------------------------------------------------------ #
    # Site (load balancing with the other cars of the grid connection)
    # ------------------------------------------------------------------ #

    @property
    def site(self):
        return self.hass.data.get(DOMAIN, {}).get("site")

    @property
    def charger_action_sensor(self) -> str:
        """The action sensor of the charger the car is on, "" without one: an automation of it acts on this car's decisions."""
        return self._action_sensor_of(current_charger_id(self.entry))

    @property
    def charger_action_sensors(self) -> list[str]:
        """The action sensors of every charger the car can use."""
        return [sensor for charger_id in self.entry.data.get(CONF_CHARGERS) or [] if (sensor := self._action_sensor_of(charger_id))]

    def _action_sensor_of(self, charger_id: str | None) -> str:
        charger = self.hass.config_entries.async_get_entry(charger_id) if charger_id else None
        return f"sensor.cjp_charger_{charger.data.get(CONF_CHARGER_NUMBER)}_charger_action" if charger is not None else ""

    def _lower_priority_chargers(self) -> list[str]:
        """The chargers of the cars with a lower priority than this one, from the options of the config entries."""
        return lower_priority_charger_power_entities(
            self.hass, self.entry.entry_id, self.config["charger"]["entity_ids"]["charger_power_entity_id"] or None, self.site_priority
        )

    def _own_meter_chargers_ahead(self) -> dict[str, float]:
        """The chargers on their own meter of the cars ahead of this one or with the same priority (utils/chargers.py)."""
        return own_meter_chargers_ahead(
            self.hass, self.entry.entry_id, self.config["charger"]["entity_ids"]["charger_power_entity_id"] or None, self.site_priority
        )

    def _all_other_chargers(self) -> list[str]:
        """Every other car's charger, whatever its priority and also on its own meter (checked for a hung reading)."""
        return lower_priority_charger_power_entities(
            self.hass, self.entry.entry_id, self.config["charger"]["entity_ids"]["charger_power_entity_id"] or None,
            float("-inf"), include_own_meter=True,
        )

    @property
    def site_priority(self) -> int:
        return int(self.config["site"]["priority"])

    @property
    def site_phase_order(self) -> str:
        return str(self.config["site"]["phase_order"])

    @property
    def site_in_phase_meter(self) -> bool:
        """Whether the site's phase sensors measure this car's charger (only an explicit False says they do not)."""
        return self.config["site"].get("charger_in_phase_meter", True) is not False

    @callback
    def async_site_recalculate(self) -> None:
        """The capacity changed (a car ahead changed its plan, the site was added/removed)."""
        if self.started:
            self._background(self.async_run_job("recalculate", include_forecast=True), "site_recalculate")

    @callback
    def async_site_limit(self) -> None:
        """A phase is above the fuse: apply the live limit now."""
        if self.started:
            self._background(self.async_run_job("site_limit"), "site_limit")

    def _local_now(self) -> datetime.datetime:
        return dt_util.now().replace(tzinfo=None, microsecond=0)

    def _background(self, coro, name: str) -> None:
        self.entry.async_create_background_task(self.hass, self._unless_unloaded(coro), name=f"cjp_{self.prefix}_{name}")

    async def _unless_unloaded(self, coro):
        """A background job that was waiting (for the job lock, or the snapshot) while the unload shut its worker down finds no
        executor to run on, before Home Assistant cancels the tasks of the entry: that is the end of the job, not an error."""
        try:
            return await coro
        except RuntimeError:
            if not self._unloaded:
                raise
            _LOGGER.debug("A job of %s was cut short by the unload", self.prefix)
            return None

    # ------------------------------------------------------------------ #
    # Setup / unload
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Startup sequence
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Triggers
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Settings entities
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # State publishing
    # ------------------------------------------------------------------ #

    async def _async_publish(self, result: JobResult, job_name: str) -> None:
        try:
            await self._async_publish_states(result, job_name)
        finally:
            # what the job worked out is kept, whatever became of telling it; also when it is cancelled (Home Assistant waits for
            # the cancelled tasks of an entry before it goes on)
            await self._async_save_databases(result)

        if "charging_loss" in result.config_updates:
            # set before the update (the listener may run inside it), and cleared when the options did not change: an
            # unchanged update calls no listener, and a flag left set would swallow the next real change (the voltage
            # repair, the settings) without the reload it needs
            self.ignore_next_update = True
            if not self.hass.config_entries.async_update_entry(
                self.entry, options={**self.entry.options, "charging_loss": result.config_updates["charging_loss"]}
            ):
                self.ignore_next_update = False
        if result.request_reload:
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    async def _async_save_databases(self, result: JobResult) -> None:
        left = set(result.db_saves)
        self.engine.saves_taken()
        try:
            for name, encoded in result.db_saves.items():
                try:
                    await self.storage.async_save(name, encoded)
                    _LOGGER.debug("Saved database %s", name)
                    self._save_failed.discard(name)
                except Exception as err:  # noqa: BLE001
                    if name not in self._save_failed:
                        _LOGGER.error("Could not save database %s, trying again after every calculation: %s", name, err)
                    self._save_failed.add(name)
                    self.engine.save_again(name)
                left.discard(name)
        finally:
            for name in left:  # cancelled in the middle
                self.engine.save_again(name)

    # whether the load balancing could not be told what the car was given (it counts with what it was told last), and whether
    # the sum of the shared circuit could not be made: each is logged once, until it works again
    _site_untold = False
    _circuit_failed = False

    def _published_current(self) -> tuple[list[int], list[int]]:
        """What the charger was told last: its amps and the circuit's per phase. A stopped charger has no current."""
        attributes = self.attributes.get("charger_action") or {}
        charging = self.data.get("charger_action") == "charge"
        return (
            [_whole_amps(self.data.get(key)) if charging else 0 for key in CHARGER_PHASE_SENSORS[:3]],
            [_whole_amps(attributes.get(key)) for key in CIRCUIT_ATTRIBUTES],
        )

    def _tell_site(self, result: JobResult, before: tuple[list[int], list[int]]) -> set[str]:
        """Give the load balancing what the job decided, before any of it is published. Returns the sensors it changed.

        A current it could not be told of is not published above what was published before (``before``): it counts with that, and
        has given the rest to the other cars. Less current, and a stop, go out."""
        keys: set[str] = set()
        patched = False
        if result.site is not None:
            try:
                patched = self.site.update_from_result(self, result.site)
            except Exception:  # noqa: BLE001 - whatever it is, the rest of the job is published
                if not self._site_untold:
                    _LOGGER.exception(
                        "%s: the load balancing could not be told what the car was given. Its current is not raised until it can (not logged again until then)",
                        self.object_prefix,
                    )
                self._site_untold = True
            else:
                if self._site_untold:  # it counts with all of it again: so does what is published
                    self._site_untold = False
                    keys |= self._publish_engine_current()
        if self._site_untold:
            keys |= self._hold_current(before)
        try:
            # a shared circuit: its sum replaces the own circuit limit before the action is published
            if self.site.circuit_patch(self) or patched:
                keys.add("charger_action")
            self._circuit_failed = False
        except Exception:  # noqa: BLE001 - as above
            if not self._circuit_failed:
                _LOGGER.exception("%s: the limit of the shared circuit could not be made. It is not raised until it can (not logged again until then)", self.object_prefix)
            self._circuit_failed = True
            keys |= self._hold_circuit(before[1])
        return keys

    def _hold_circuit(self, before: list[int]) -> set[str]:
        attributes = self.attributes.setdefault("charger_action", {})
        for key, amps in zip(CIRCUIT_ATTRIBUTES, before):
            attributes[key] = min(amps, _whole_amps(attributes.get(key)))
        return {"charger_action"}

    def _hold_current(self, before: tuple[list[int], list[int]]) -> set[str]:
        attributes = self.attributes.setdefault("charger_action", {})
        held = [min(amps, _whole_amps(self.data.get(key))) for amps, key in zip(before[0], CHARGER_PHASE_SENSORS)]
        for i, (key, amps) in enumerate(zip(CHARGER_PHASE_SENSORS, held), start=1):
            self.data[key] = attributes[f"phase_{i}_amps"] = amps
        self.data["charging_watts"] = sum(held) * self.config["charger"]["power_voltage"]
        if sum(held) <= 0 and self.data.get("charger_action") == "charge":
            self.data["charger_action"] = "stop"  # (a blueprint starts the charger on "charge" also with 0 A, and on the mode "error")
            attributes["mode"] = "normal"
        return {"charger_action", *CHARGER_PHASE_SENSORS} | self._hold_circuit(before[1])

    def _publish_engine_current(self) -> set[str]:
        """What was held back: the engine still has it as it was decided (the job lock is held, so no job runs in it)."""
        keys = {key for key in ("charger_action", *CHARGER_PHASE_SENSORS) if key in self.engine.sensor_states}
        for key in keys:
            self.data[key] = self.engine.sensor_states[key]
        self.attributes["charger_action"] = dict(self.engine.sensor_attrs.get("charger_action", {}))
        return keys

    async def _async_publish_states(self, result: JobResult, job_name: str) -> None:
        keys = set(result.states) | set(result.attributes)
        before = self._published_current()
        for key in keys:
            if key in result.states:
                self.data[key] = result.states[key]
            if key in result.attributes:
                self.attributes[key] = result.attributes[key]
        if self.site is not None:
            keys |= self._tell_site(result, before)
        self.last_job = {
            "job": job_name,
            "worker_thread": result.worker_thread,
            "duration_seconds": round(result.duration, 3),
            "finished": dt_util.now().isoformat(timespec="seconds"),
            "error": str(result.error) if result.error else None,
        }
        rule_attributes = self.attributes.setdefault("current_charging_rule", {})
        rule_attributes.update(last_job=job_name, worker_thread=result.worker_thread, calculation_seconds=round(result.duration, 3))
        keys.add("current_charging_rule")
        for key, limits in result.setting_limits.items():
            self.setting_limits.setdefault(key, {}).update(limits)
            keys.add(key)
        for key in keys:
            async_dispatcher_send(self.hass, self.signal, key)

        for key, value in result.settings.items():
            self.async_set_setting(key, value, source="engine")
        for event_type, data in result.events:
            async_dispatcher_send(self.hass, self.signal, ("event", event_type, data))
        if result.charger_unplugged:
            async_forget_unplugged_car(self.hass, self.entry)
        if self.health_watcher is not None:
            try:
                for kind in result.charger_problems:
                    self.health_watcher.record_charger_problem(kind)
                if result.charger_meter is not None:
                    self.health_watcher.record_charger_meter(result.charger_meter)
            except Exception:  # noqa: BLE001 - a repair must never stop the notifications of the job below
                _LOGGER.exception("Could not record the charger events of %s", self.object_prefix)

        self.problem_conditions(result.conditions)
        self.wh_history_noted(result.wh_history)

        for message, title, notification_id in result.notifications:
            persistent_notification.async_create(self.hass, message, title=title, notification_id=notification_id)
        for notification in result.mobile_notifications:
            await self._async_notify(notification)
        for update in result.live_updates:
            await self._async_live_update(update)

    async def _async_notify(self, notification: dict) -> None:
        """mynotify.my_notify: the configured notify services (default: notify.notify)."""
        services = self.config.get("notify_list") or ["notify"]
        for target in services:
            name = target.split(".", 1)[1] if "." in target else target
            try:
                if self.hass.services.has_service("notify", name):
                    await self.hass.services.async_call("notify", name, notification, blocking=False)
                elif self.hass.services.has_service("notify", "send_message") and self.hass.states.get(f"notify.{name}") is not None:
                    data = {"entity_id": f"notify.{name}", "message": notification["message"], "title": notification["title"]}
                    await self.hass.services.async_call("notify", "send_message", data, blocking=False)
                else:
                    _LOGGER.warning("Notify service notify.%s not found. Notification not sent", name)
            except HomeAssistantError as err:
                _LOGGER.error("Error in service call notify.%s: %s", name, err)

    def live_update_services(self) -> list[str]:
        """The Companion App services the live notification goes to: the ``mobile_app_*`` ones of the notify list (all the
        registered ones when the list is empty). Never another service: a Telegram or a group would show "clear_notification" as
        text and every update as a message of its own."""
        registered = self.hass.services.async_services().get("notify", {})
        listed = [target.split(".", 1)[1] if "." in target else target for target in self.config.get("notify_list") or []]
        names = listed if listed else list(registered)
        return sorted({name for name in names if name.startswith("mobile_app_") and name in registered})

    async def _async_live_update(self, update: dict) -> None:
        """Start, update or clear the live notification (engine/control/live_status.py) on the phones."""
        for name in self.live_update_services():
            try:
                await self.hass.services.async_call("notify", name, update, blocking=False)
            except Exception as err:  # noqa: BLE001 - a phone that fails must not skip the saving after it
                _LOGGER.error("Error in service call notify.%s: %s", name, err)

    # ------------------------------------------------------------------ #
    # Worker jobs
    # ------------------------------------------------------------------ #

    _closing = False

    @property
    def unloaded(self) -> bool:
        """async_unload has begun: a job that fails with a RuntimeError was cut short by it."""
        return self._unloaded

    def _refuse_when_closing(self) -> None:
        """A job that waited for the lock while the unload closes the worker ends as on the closed worker (RuntimeError)."""
        if self._closing:
            raise RuntimeError(f"{self.object_prefix} is being unloaded")

    async def async_run_job(self, job_name: str, *args, include_prices: bool = False, include_forecast: bool = False, price_trial: bool = False, compare_prices: bool = False) -> JobResult:
        """Collect a snapshot on the event loop and run the job in the worker thread."""
        # other integrations' forecasts are asked for before the lock: one that hangs must not hold up the other jobs, above all
        # the load balancing's limit (and the snapshot, with the site's capacity, is of the time the job runs)
        weather = solar_rows = None
        if include_forecast and self._weather_wanted():
            weather = await self._async_weather_forecasts()
        if include_forecast and self.solar_configured and not self._solcast_snapshot():
            solar_rows = await self._async_energy_forecast_snapshot()
        async with self._job_lock:
            self._refuse_when_closing()
            snapshot = await self._async_snapshot(
                include_prices=include_prices, include_forecast=include_forecast, weather=weather, solar_rows=solar_rows, price_trial=price_trial,
                compare_prices=compare_prices,
            )
            func = getattr(self.engine, job_name)
            result = await self._async_in_worker(snapshot, func, *args)
            await self._async_publish(result, job_name)
            if not price_trial:  # a trial of the prices is no job of the history and the snapshots of the debug export
                self.debug.record(job_name, args, snapshot, result, self.data.get("current_charging_rule"))
            _LOGGER.debug("Job %s ran in %s for %.3fs", job_name, result.worker_thread, result.duration)
            return result

    async def _async_in_worker(self, snapshot: Snapshot, func: Callable, *args) -> JobResult:
        """Run a job of the engine in the worker thread. The caller holds _job_lock."""
        return await self.hass.loop.run_in_executor(self._executor, partial(self.engine.run_job, snapshot, func, *args))

    # ------------------------------------------------------------------ #
    # Recorder buffers
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Charging loss per power (engine/loss/)
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Charging economy per month (engine/economy.py)
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Analysis: drives against the outdoor temperature (engine/analysis)
    # ------------------------------------------------------------------ #

    # ------------------------------------------------------------------ #
    # Services
    # ------------------------------------------------------------------ #

    async def async_debug_info(self) -> str:
        extra = {
            "status": {
                "started": self.started,
                "buffered_rows": {e: len(rows) for e, rows in self._buffers.items()},
                "statistics_rows": {e: len(rows) for e, rows in self._statistics.items()},
            },
            "worker": self.last_job,
        }
        result = await self.async_run_job("debug_info", extra)
        return result.value or ""

    @callback
    def async_enforce_planning(self) -> None:
        self.async_press("enforce_planning")

    async def async_add_public_charging_session(self, **data) -> dict:
        result = await self._async_run_kwargs("manual_add_public_charging_session", data)
        return result.value or {}

    async def _async_run_kwargs(self, job_name: str, kwargs: dict) -> JobResult:
        async with self._job_lock:
            self._refuse_when_closing()
            snapshot = await self._async_snapshot()
            func = partial(getattr(self.engine, job_name), **kwargs)
            result: JobResult = await self.hass.loop.run_in_executor(self._executor, partial(self.engine.run_job, snapshot, func))
            await self._async_publish(result, job_name)
            self.debug.record(job_name, (kwargs,), snapshot, result, self.data.get("current_charging_rule"))
            return result
