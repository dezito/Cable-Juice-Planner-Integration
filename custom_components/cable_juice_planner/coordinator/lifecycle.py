"""Setup, startup and unload of the coordinator."""
from __future__ import annotations

import asyncio
import datetime
import logging
from functools import partial
from logging.handlers import QueueHandler, QueueListener, RotatingFileHandler
from queue import SimpleQueue
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.config_entries import SIGNAL_CONFIG_ENTRY_CHANGED, ConfigEntry, ConfigEntryChange
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, Event, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import translation
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.util import dt as dt_util

from ..management.backup import async_load_backup, async_restore_databases, pending_restores
from ..const import DOMAIN, ENTITY_UNAVAILABLE_STATES, MIGRATED_LAST_FULL_CHARGE, PRICE_CORRECTION_MAX, SIGNAL_CHARGER_LINKS, SIGNAL_HELP_VALUES_CHANGED, TITLE, normalize_language, price_scale
from ..engine import CJPEngine
from ..management.dependency_checks import DependencyWatcher
from ..management.health_checks import HealthWatcher
from ..prices import stromligning_entities_to_watch
from ..prices.currency import energypriceforecast_entities
from ..utils.formatting import load_texts
from ..utils.solcast import solcast_endings_for_days
from ..utils.helpers import float_or_none
from .constants import UNLOAD_SAVE_SECONDS
from ..management.storage import load_legacy_databases

_LOGGER = logging.getLogger(__name__)

# the startup waits for configured entities (_async_validate_entities); the tests set the seconds to 0 (tests/conftest.py)
MISSING_ENTITY_RETRY_SECONDS = 120
UNAVAILABLE_ENTITY_CHECK_SECONDS = 5
UNAVAILABLE_ENTITY_CHECKS = 24  # 2 minutes in all


class CoordinatorLifecycle:
    """Setup, startup, restore of a backup, file log and unload."""

    async def async_setup(self) -> None:
        language = normalize_language(self.config.get("language"), normalize_language(self.hass.config.language))
        cap = PRICE_CORRECTION_MAX * price_scale(self.config)
        self.texts = await self.hass.async_add_executor_job(load_texts, language, self.hass.config.currency, self.distance_unit, cap)
        # entity names in the same language (HA would name translation_key entities in its own UI
        # language), English is the fallback for missing keys
        translations = await translation.async_get_translations(self.hass, language, "entity", {DOMAIN})
        self.entity_names = {
            key.removeprefix(f"component.{DOMAIN}.entity.").removesuffix(".name"): name
            for key, name in translations.items()
            # component.<domain>.entity.<platform>.<key>.name (not state or state_attributes names)
            if key.startswith(f"component.{DOMAIN}.entity.") and key.endswith(".name") and key.count(".") == 5
        }
        self.engine = CJPEngine(self.config, self.object_prefix, self.texts, title=self.title)
        # before the first snapshot and the history buffers: the states the charger blueprint adds (coordinator/status_states.py)
        try:
            await self._async_load_status_aliases()
        except Exception:  # noqa: BLE001 - a file that can't be read: the built in states alone (never stops the setup)
            _LOGGER.debug("Could not read the states of the charger blueprint", exc_info=True)
        self._start_status_aliases()
        if self.site is not None:
            self.site.register(self)

        if self.config.get("enable_diagnostic_file_log"):
            await self._async_enable_file_log()
        # Home Assistant stopping does not unload the entries, and the what-if thread (a worker thread of an executor) is
        # waited for when the process exits: a replay with minutes left would hold up the stop or the restart
        self.entry.async_on_unload(self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._on_ha_stop))
        # always: the chargers on their own meter of the cars ahead are added whatever ignore_cjp_chargers says
        self.entry.async_on_unload(async_dispatcher_connect(self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._on_config_entry_changed))
        watched = self._start_dependency_checks()
        await self._async_start_health_checks(watched)
        self._start_problems()

        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        for entity_id in {*self.configured_entities, *self.price_entities}:
            entry = ent_reg.async_get(entity_id)
            platform = entry.platform if entry else None
            if entry and entry.device_id and (device := dev_reg.async_get(entry.device_id)) and device.identifiers:
                # ev.py used the domain of the first device identifier
                platform = next(iter(device.identifiers))[0]
            self._platforms[entity_id] = platform

        await self._async_apply_restore()
        self.set_charging_rule(f"📟{self.t('ui.init.script_starting')}")

    def _start_dependency_checks(self) -> frozenset[str]:
        """Repairs for Strømligning, Solcast and Energy Price Forecast sensors this car needs but that are disabled or not provided.
        Returns the sensors they judge (the health checks leave them out)."""
        stromligning = stromligning_entities_to_watch(self.config["prices"]["entity_ids"])
        forecast_entity = self.config["solar"]["entity_ids"]["forecast_entity_id"] if self.solar_configured else ""
        watcher = DependencyWatcher(
            self.hass, self.entry, self.prefix, stromligning, forecast_entity, solcast_endings_for_days(7),
            price_forecast_entities=energypriceforecast_entities(self.config["prices"]["entity_ids"]),
        )
        watcher.start()
        self.entry.async_on_unload(watcher.stop)
        return watcher.watched_entities

    async def _async_start_health_checks(self, watched: frozenset[str]) -> None:
        """Repairs for what this car needs and for what went wrong with it (management/health_checks.py)."""
        charger = self.config["charger"]["entity_ids"]
        ev = self.config["ev_car"]["entity_ids"]
        home = self.config["home"]["entity_ids"]
        solar = self.config["solar"]["entity_ids"]
        watcher = HealthWatcher(
            self.hass,
            self.entry,
            self.prefix,
            entities=[*self.configured_entities, *self.price_entities],
            watched=watched,
            charger_power_entities=[charger["charger_power_entity_id"]],
            power_entities=[
                home["power_consumption_entity_id"],
                home["powerwall_watt_flow_entity_id"],
                solar["production_entity_id"],
                # the chargers of the other cars are read by the other car's entry, not here
                *(entity_id for entity_id in home["ignore_consumption_from_entity_ids"] if entity_id not in self.auto_ignored_entities),
            ],
            battery_entities=[home["powerwall_battery_level_entity_id"], ev["usable_battery_level_entity_id"] if self.ev_configured else ""],
            energy_entities=[charger["kwh_meter_entity_id"], charger["lifetime_kwh_meter_entity_id"]],
            status_entity=charger["status_entity_id"],
            consumption_entity=home["power_consumption_entity_id"],
            charger_in_house_meter=self.config["home"].get("charger_in_house_meter", True),
            close_circuit_on_stop=self.config["charger"].get("close_circuit_on_stop") is True,
            action_sensor=f"sensor.{self.object_prefix}_charger_action",
            charger_action_sensors=lambda: self.charger_action_sensors,
            automations_path=self.hass.config.path(AUTOMATION_CONFIG_PATH),
            price_problems=self._price_unit_problems,
            price_hour_missing=self._price_hour_missing,
            canonical_status=self.canonical_status,
            lost_unit=lambda entity_id: self.engine.charger_meter_lost_unit(entity_id),
        )
        await watcher.async_load()
        watcher.start()
        self.entry.async_on_unload(watcher.stop)
        self.health_watcher = watcher

    def _price_unit_problems(self) -> tuple[list[tuple[str, str]], bool] | None:
        """The price entities in a wrong unit (CombinedPriceProvider.price_unit_problems); None while there is no price provider
        yet, so the repair is not judged. Only reads the states."""
        provider = self.price_provider
        if provider is None:
            return None
        return provider.price_unit_problems(self.hass.states.get)

    def _price_hour_missing(self) -> bool | None:
        """Whether no price (real or forecast) covers the current hour (CombinedPriceProvider.buy_price_missing_at); None while
        that is not judged (no provider or no snapshot yet, or the hour's tariffs are lost). Only reads the prices."""
        provider = self.price_provider
        if provider is None:
            return None
        return provider.buy_price_missing_at(self._local_now())

    @callback
    def _on_config_entry_changed(self, change: ConfigEntryChange, entry: ConfigEntry) -> None:
        """A car was added, removed, enabled, disabled, got another charger or priority, or had its charger moved into or
        out of the house meter (charger_in_house_meter): start again with the new lists.

        The signal also comes for every state change of a car's entry (loading, reloading), so the chargers of the cars
        with a lower priority (only while ignore_cjp_chargers is on) and the chargers on their own meter of the cars ahead
        (always) are compared with the ones this start used; only a real difference reloads, and only once.
        A reload changes nothing in the options of the other cars, so the cars never reload each other in turn.
        """
        if entry.domain != DOMAIN or entry.entry_id == self.entry.entry_id or self._chargers_reload_scheduled:
            return
        lower = self._lower_priority_chargers() if self.config["home"]["ignore_cjp_chargers"] else []
        if lower == self.lower_priority_chargers and self._own_meter_chargers_ahead() == self.added_chargers:
            return
        self._chargers_reload_scheduled = True
        _LOGGER.info("The chargers of the other cars changed, reloading %s to count their consumption right", self.entry.title)
        self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    async def _async_apply_restore(self) -> None:
        """Databases and settings of a backup imported or chosen in the config flow (management/backup.py)."""
        name = pending_restores(self.hass).pop(self.entry.entry_id, None)
        if name is None and (name := self.entry.data.get("restore_backup")):
            # only once, the restored databases are saved from now on
            data = {key: value for key, value in self.entry.data.items() if key != "restore_backup"}
            self.hass.config_entries.async_update_entry(self.entry, data=data)
        if not name:
            return
        try:
            backup = await async_load_backup(self.hass, name)
        except HomeAssistantError as err:
            _LOGGER.error("Could not restore the Cable Juice Planner backup: %s", err)
            return
        restored = await async_restore_databases(self.storage, backup)
        self.restore_settings = dict(backup.get("settings") or {})
        _LOGGER.info("Restored backup %s: databases %s, %s settings", name, ", ".join(restored) or "none", len(self.restore_settings))
        persistent_notification.async_create(
            self.hass,
            self.t("ui.backup.imported", file=name, databases=", ".join(restored) or "-"),
            title=f"📟{self.title}",
            notification_id=f"{self.object_prefix}_backup",
        )

    @callback
    def async_start(self) -> None:
        """Start once the platforms (and the restored settings) are set up."""
        if self.hass.state is CoreState.running:
            self._start_background()
        else:
            self._started_unsub = self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, self._start_background)

    @callback
    def _on_ha_stop(self, _event: Event) -> None:
        """Home Assistant is stopping: a running What-if stops at its next plan (no job can be run from now on)."""
        self._what_if_closed = True
        self._what_if_cancel.set()

    @callback
    def _start_background(self, _event: Event | None = None) -> None:
        self._started_unsub = None
        self._background(self._async_startup(), "startup")

    async def async_unload(self) -> None:
        self._unloaded = True
        if self.site is not None:
            self.site.unregister(self.entry.entry_id)
        if self._started_unsub:
            self._started_unsub()
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._settings_debounce:
            self._settings_debounce()
        # the price trigger's timers (coordinator/events.py): a change waiting for its check, the window, the retry of a plan
        for timer in ("_price_debounce", "_price_ceiling", "_price_window", "_price_retry"):
            if (cancel := getattr(self, timer)) is not None:
                cancel()
                setattr(self, timer, None)
        self._price_dirty = False
        self._price_due = False
        self._price_owed = False
        if self._charging_loss_timeout:
            self._charging_loss_timeout()
        # a running test of the charger automation puts the plan back while the worker still runs
        await self.async_unload_charger_test()
        for task in (self._public_cost_task, *self._tasks):
            if task and not task.done():
                task.cancel()
        self._what_if_closed = True
        self._what_if_cancel.set()  # a running What-if stops at its next connection instead of planning on after the unload
        self._what_if_executor.shutdown(wait=False, cancel_futures=True)
        await self.async_close_history()  # an import or export of the history that is going on is finished, or stopped
        self._closing = True
        await self._async_save_unsaved()
        self.started = False  # whoever still holds this instance (the site's delayed release) gets no job started on it
        self._executor.shutdown(wait=False, cancel_futures=True)
        await self._async_disable_file_log()

    async def _async_save_unsaved(self) -> None:
        """The databases a job could not save are tried once more: no job comes after this. It is the worker that is asked: a job whose
        task the unload stopped can still be running there, and only at its end it says what it changed."""
        if self.engine is None:
            return
        try:
            # (a job that is being saved now: then nothing is left)
            async with asyncio.timeout(UNLOAD_SAVE_SECONDS), self._job_lock:
                for name, encoded in (await self.hass.loop.run_in_executor(self._executor, self._unsaved_databases)).items():
                    try:
                        await self.storage.async_save(name, encoded)
                    except Exception as err:  # noqa: BLE001 - the others are saved, and the unload goes on
                        _LOGGER.error("Could not save database %s before the unload: %s", name, err)
        except Exception as err:  # noqa: BLE001 - also the time that ran out: the unload goes on
            _LOGGER.error("Could not save the last changes of %s before the unload: %s", self.object_prefix, repr(err))

    async def _async_enable_file_log(self) -> None:
        log_path = self.hass.config.path(f"cable_juice_planner_{self.prefix}.log")

        def _create_handler() -> RotatingFileHandler:
            handler = RotatingFileHandler(log_path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s (%(threadName)s) [%(name)s] %(message)s"))
            return handler

        file_handler = await self.hass.async_add_executor_job(_create_handler)
        queue: SimpleQueue = SimpleQueue()
        self._log_handler = QueueHandler(queue)
        self._log_handler.setLevel(logging.DEBUG)
        self._log_listener = QueueListener(queue, file_handler)
        self._log_listener.start()
        package_logger = logging.getLogger(__package__.rpartition(".")[0])
        package_logger.addHandler(self._log_handler)
        if package_logger.getEffectiveLevel() > logging.DEBUG:
            package_logger.setLevel(logging.DEBUG)

    async def _async_disable_file_log(self) -> None:
        if self._log_handler:
            logging.getLogger(__package__.rpartition(".")[0]).removeHandler(self._log_handler)
            self._log_handler = None
        if self._log_listener:
            listener = self._log_listener
            self._log_listener = None
            await self.hass.async_add_executor_job(listener.stop)

    async def _async_startup(self) -> None:
        # All config entries receive homeassistant_started together. Yield once,
        # then wait for the shared site entry before the first car calculation.
        await asyncio.sleep(0)
        if (site := self.site) is not None:
            await site.async_wait_started()
        t = self.t
        log_lines: list[str] = []
        job_error: BaseException | None = None
        _LOGGER.info("Cable Juice Planner %s starting, calculations run in thread cjp_%s_worker_0", self.prefix, self.prefix)
        try:
            await self._async_validate_entities()

            self.set_charging_rule(f"📟{t('ui.startup.loading_db')}")
            databases = await self.storage.async_load()
            missing = [name for name, value in databases.items() if value is None]
            if missing and self.legacy_prefix:
                legacy = await self.hass.async_add_executor_job(load_legacy_databases, self.hass.config.config_dir, self.legacy_prefix)
                imported = [name for name in missing if name in legacy]
                for name in imported:
                    databases[name] = legacy[name]
                if imported:
                    log_lines.append(f"📟{t('ui.startup.imported_databases', databases=', '.join(sorted(imported)))}")
            if databases.get("runtime") is None and self.legacy_prefix:
                databases["runtime"] = await self._async_legacy_runtime_state()
            if (migrated := self.entry.data.get(MIGRATED_LAST_FULL_CHARGE)) and (moment := dt_util.parse_datetime(migrated)):
                # the value of the former datetime entity (version 2.3)
                runtime = databases.get("runtime") or {}
                runtime.setdefault("sensors", {}).setdefault("last_full_charge", dt_util.as_local(moment).replace(tzinfo=None))
                databases["runtime"] = runtime

            # Home Assistant cancels this task only after async_unload, which can wait (for a job, for what is being saved): what is
            # started meanwhile is never stopped. So the unload is asked for before the listener, the startup job and the triggers
            if self._unloaded:
                return
            self.set_charging_rule(f"📟{t('ui.startup.loading_history')}")
            await self._async_setup_buffers()
            _LOGGER.info("History buffers: %s", ", ".join(f"{e} {len(rows)}" for e, rows in self._buffers.items()) or "none")
            odometer_history = await self._async_odometer_history(databases.get("charging_history"))
            if self._unloaded:
                return

            result = await self.async_run_job("startup", databases, odometer_history, include_prices=True, include_forecast=True)
            if self._unloaded:
                return
            info = result.value or {}
            if result.error:
                # run_job caught it: the start is not a success even though nothing was raised here
                job_error = result.error
                _LOGGER.error("Cable Juice Planner startup job failed: %s %s", job_error, type(job_error))
                log_lines.append(f"⛔Error during startup: {job_error}")
            # the help texts of the entities (the solar steps table) are now complete
            async_dispatcher_send(self.hass, self.signal, SIGNAL_HELP_VALUES_CHANGED)
            configured = t("ui.startup.configuration.configured")
            not_configured = t("ui.startup.configuration.not_configured")
            distance = t("ui.common.distance_type")
            log_lines[:0] = [
                "---",
                f"### 🚗{TITLE}🔋🌞📅 ({self.prefix})",
                "",
                f"**{t('ui.startup.configuration.header')}:**",
                f"📟{t('ui.startup.configuration.charger')}: {configured if info.get('charger_configured') else not_configured}",
                f"📟{t('ui.startup.configuration.ev')}: {configured if info.get('ev_configured') else not_configured}",
                f"📟{t('ui.startup.configuration.solar')}: {configured if info.get('solar_configured') else not_configured}",
                f"📟{t('ui.startup.configuration.powerwall')}: {configured if info.get('powerwall_configured') else not_configured}",
                "",
            ]
            if info:
                log_lines += [
                    "",
                    f"🚗{t('ui.startup.ev.range')}: {info['range']:.2f} {distance}",
                    f"🚗{t('ui.startup.ev.battery_level')}: {info['battery_level']:.0f}%",
                    f"🚗{t('ui.common.distance_percentage')}: {info['distance_per_percentage']:.2f} {distance}",
                    f"🚗{t('ui.startup.ev.estimated_range')}: {info['estimated_range']:.2f} {distance}",
                    "",
                    *info.get("amps_report", "").splitlines(),
                    "",
                    f"📟{t('ui.startup.calc_charging_plan')}",
                ]
            self._register_triggers()
            # the days missing in the consumption history, from the long-term statistics (after the databases are loaded);
            # in the background, so a slow recorder never holds up the control (new hours plan again by themselves)
            self._background(self._async_power_values_backfill(), "power_values_backfill")
            self.started = True
            # a price that changed between the startup read and the listener (or while the read ran) is checked now
            self._price_dirty = True
            self._price_at_startup = True
            self._price_step()
            # its charger may be waiting for this car (charger_unit.py)
            async_dispatcher_send(self.hass, SIGNAL_CHARGER_LINKS)
            # the first time the whole history, then every hour the last day
            backfill = not self.engine.charging_loss_backfilled() or not self.engine.soc_power_statistics_read()
            self._background(self._async_charging_loss_refresh(backfill=backfill), "charging_loss_history")
            self._background(self._async_economy_refresh(), "economy")
            self._background(self._async_analysis_refresh(), "analysis")
            self._background(self._async_distance_refresh(), "learned_distance")
            if self.last_job.get("worker_thread"):
                log_lines.append(f"📟Worker: {self.last_job['worker_thread']}")
        except Exception as err:  # noqa: BLE001
            if self._unloaded:  # the worker closed under it: no failed start, the next one tells its own
                _LOGGER.debug("The startup of %s was cut short by the unload", self.prefix, exc_info=True)
                return
            _LOGGER.exception("Error during Cable Juice Planner startup")
            log_lines.append(f"⛔Error during startup: {err}")
            self.set_charging_rule(f"⛔{t('ui.init.script_stopped')}.\n{t('ui.init.check_log')}:\n{err}")
            self._startup_failed_notification(log_lines)
            self.problem_start(failed=True)
        else:
            self.problem_start(failed=bool(job_error))
            if job_error:
                self.set_charging_rule(f"⛔{t('ui.init.script_stopped')}.\n{t('ui.init.check_log')}:\n{job_error}")
                self._startup_failed_notification(log_lines)
            else:
                # a successful start only goes to the log
                persistent_notification.async_dismiss(self.hass, f"{self.prefix}_startup_notification")
        finally:
            for line in log_lines:
                if line.strip("-# "):
                    _LOGGER.info(line.lstrip("#* ").replace("**", ""))

    def _startup_failed_notification(self, log_lines: list[str]) -> None:
        """A failed start stays visible until the next start (a successful one only goes to the log)."""
        persistent_notification.async_create(
            self.hass,
            "\n".join(log_lines),
            title=f"⛔{self.title} {self.t('ui.init.script_stopped')}",
            notification_id=f"{self.prefix}_startup_notification",
        )

    async def _async_legacy_runtime_state(self) -> dict:
        """State the PyScript version kept in helpers and template sensors.

        Right after a restart the PyScript template sensors are 'unavailable' until
        PyScript has set them, so like get_state(try_history=True) the last value of the
        last 24 hours in the recorder is used then.
        """
        legacy = self.legacy_prefix
        last_battery_level = f"sensor.{legacy}_drive_efficiency_last_battery_level"
        public_session = f"binary_sensor.{legacy}_public_charging_session_done"
        legacy_full_charge = self.hass.states.get(f"input_datetime.{legacy}_last_full_charge")
        numeric = {
            "kwh_charged_by_solar": f"input_number.{legacy}_kwh_charged_by_solar",
            "drive_efficiency_last_battery_level": last_battery_level,
            "drive_efficiency_last_odometer": f"sensor.{legacy}_drive_efficiency_last_odometer",
        }
        states: dict[str, State | None] = {entity_id: self.hass.states.get(entity_id) for entity_id in (*numeric.values(), public_session)}
        stale = [
            entity_id for entity_id, state in states.items()
            if state is None or (entity_id == public_session and state.state not in ("on", "off")) or (entity_id != public_session and float_or_none(state.state) is None)
        ]
        if stale and "recorder" in self.hass.config.components:
            from homeassistant.components.recorder import get_instance, history  # noqa: PLC0415

            end = dt_util.utcnow()
            try:
                recorded = await get_instance(self.hass).async_add_executor_job(
                    partial(history.get_significant_states, self.hass, end - datetime.timedelta(days=1), end, stale, None,
                            include_start_time_state=True, significant_changes_only=False, minimal_response=False, no_attributes=False)
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("Could not load the history of the PyScript entities: %s", err)
                recorded = {}
            for entity_id in stale:
                for state in reversed(recorded.get(entity_id, [])):
                    if not isinstance(state, State):
                        continue
                    if (state.state in ("on", "off")) if entity_id == public_session else (float_or_none(state.state) is not None):
                        states[entity_id] = state
                        break

        runtime: dict[str, Any] = {"sensors": {}}
        for key, entity_id in numeric.items():
            state = states[entity_id]
            if state is not None and (value := float_or_none(state.state)) is not None:
                runtime["sensors"][key] = value
        if (state := states[last_battery_level]) is not None:
            runtime["last_battery_level_attributes"] = {
                key: value for key, value in state.attributes.items() if key.startswith("battery_level_expenses") or key == "last_drive_efficiency_data"
            }
        if legacy_full_charge is not None and (moment := dt_util.parse_datetime(legacy_full_charge.state)):
            runtime["sensors"]["last_full_charge"] = moment.replace(tzinfo=None)
        if (state := states[public_session]) is not None:
            runtime["public_charging_session_done"] = state.state if state.state in ("on", "off") else "off"
            runtime["public_charging_session"] = list(state.attributes.get("public_charging_session") or [])
        return runtime

    async def _async_validate_entities(self) -> None:
        t = self.t
        self.set_charging_rule(f"📟{t('ui.validation_procedure.entity_validation')}")
        entities = [*self.configured_entities, *self.price_entities]
        missing = [e for e in entities if self.hass.states.get(e) is None]
        if missing:
            _LOGGER.warning("Entities not found, retrying in 2 minutes: %s", ", ".join(missing))
            self.set_charging_rule(f"📟{t('ui.validation_procedure.entity_missing_try_again')}")
            await asyncio.sleep(MISSING_ENTITY_RETRY_SECONDS)
            missing = [e for e in entities if self.hass.states.get(e) is None]
            if missing:
                persistent_notification.async_create(
                    self.hass,
                    "- " + "\n- ".join(missing) + f"\n\n{t('ui.validation_procedure.check_entity_ids')}",
                    title=f"{self.title} {t('ui.validation_procedure.missing_entity_ids_title')}",
                    notification_id=f"{self.prefix}_validation_procedure_missing_entity_ids",
                )

        def _unavailable() -> list[str]:
            return [e for e in entities if (state := self.hass.states.get(e)) is not None and state.state in ENTITY_UNAVAILABLE_STATES]

        unavailable = _unavailable()
        if not missing and not unavailable:
            _LOGGER.info("All %s configured entities are present and available", len(entities))
        if unavailable:
            _LOGGER.warning("Entities unavailable, waiting up to 2 minutes: %s", ", ".join(unavailable))
            self.set_charging_rule(f"📟{t('ui.validation_procedure.entity_unavailable_try_again')}")
            for _ in range(UNAVAILABLE_ENTITY_CHECKS):
                await asyncio.sleep(UNAVAILABLE_ENTITY_CHECK_SECONDS)
                unavailable = _unavailable()
                if not unavailable:
                    break
            if unavailable:
                persistent_notification.async_create(
                    self.hass,
                    "- " + "\n- ".join(unavailable) + f"\n\n{t('ui.validation_procedure.check_entity_ids')}",
                    title=f"{self.title} {t('ui.validation_procedure.unavailable_entity_ids_title')}",
                    notification_id=f"{self.prefix}_validation_procedure_unavailable_entity_ids",
                )
        self.set_charging_rule(f"📟{t('ui.init.script_starting')}")
