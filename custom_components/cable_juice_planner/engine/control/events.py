"""Startup, triggers and state changes."""
from __future__ import annotations

import datetime
import logging
import threading
import math

from ...const import (
    CHARGING_METHOD_OFF,
    CHARGER_CHARGING_STATUS,
    CHARGER_COMPLETED_STATUS,
    CHARGER_NOT_READY_STATUS,
    CHARGER_PLUGGED_UNKNOWN_STATUS,
    CHARGER_READY_STATUS,
    DB_NAMES,
    ENTITY_UNAVAILABLE_STATES,
    EV_UNPLUGGED_STATES,
)
from ...utils.helpers import reset_datetime
from ..energy.power import ESTIMATED_KEY
from ...prices.factory import create_price_provider
from ...prices.intervals import isolated_interval_state
from ..pricing import price_maps, price_maps_verdict

_LOGGER = logging.getLogger(__name__)
# the trip's settings (coordinator/constants.py TRIP_KEYS; not imported here: the coordinator imports the engine)
TRIP_KEYS = ("trip_charge_procent", "trip_range_needed", "trip_date_time", "trip_homecoming_date_time")

PRICE_PACKAGE_LOGGER = "custom_components.cable_juice_planner.prices"


class _NoWarnings(logging.Filter):
    """Drops what the price providers log at warning and above, but only on the thread of the trial: another car's read (another
    thread) still logs its warnings."""

    def __init__(self) -> None:
        super().__init__()
        self.thread = threading.get_ident()

    def filter(self, record: logging.LogRecord) -> bool:
        return threading.get_ident() != self.thread or record.levelno < logging.WARNING


def _quiet_price_logs() -> list[tuple[logging.Logger, logging.Filter]]:
    """Adds the filter to every existing logger of the price providers (a record is filtered on the logger it is written to). The
    loggers are looked up by name, so a name that has no logger yet creates none."""
    quiet = []
    for name, logger in list(logging.Logger.manager.loggerDict.items()):
        if name.startswith(PRICE_PACKAGE_LOGGER) and isinstance(logger, logging.Logger):
            filt = _NoWarnings()
            logger.addFilter(filt)
            quiet.append((logger, filt))
    return quiet


def _restore_price_logs(quiet: list[tuple[logging.Logger, logging.Filter]]) -> None:
    for logger, filt in quiet:
        logger.removeFilter(filt)


class ControlEvents:
    """Startup, triggers and state changes."""

    def trip_reset(self) -> None:
        self.record_trip_days()  # the dates of a trip that has started outlive its settings
        self.set_setting("trip_charge_procent", 0.0)
        self.set_setting("trip_range_needed", 0.0)
        self.set_setting("trip_date_time", None)
        self.set_setting("trip_homecoming_date_time", None)
        if self.is_ev_configured():
            self.set_setting("trip_preheat", False)

    # a trip's settings are reset two hours after its departure; the car is away until the homecoming all the same
    def remember_trip_away(self) -> None:
        """Before the reset of a trip that has left: keep when it departs and comes home."""
        departure, homecoming = self.get_trip_date_time(), self.get_trip_homecoming_date_time()
        if departure != reset_datetime() and homecoming != reset_datetime() and departure <= self.now() < homecoming:
            self._set_trip_away({"departure": departure, "homecoming": homecoming, "left": False})

    def _set_trip_away(self, trip: dict | None) -> None:
        if trip != self.trip_away:
            self.trip_away = trip
            self.mark_dirty("runtime")
        self._job_cache.pop("trip_away_counts", None)

    def car_seen_home(self) -> bool:
        """The car is home: by is_ev_home(), and a car without its integration also by the charger showing it plugged in.
        That car is charged whatever a stale location says, so neither a remembered trip nor a night shift must stop it."""
        if self.is_ev_home():
            return True
        if self.is_ev_configured():
            return False
        status = self.get_state(self.config["charger"]["entity_ids"]["status_entity_id"], error_state="unavailable")
        return status in CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_PLUGGED_UNKNOWN_STATUS

    def _location_says_away(self) -> bool:
        """A configured location shows the car away (then a new departure is the trip's next leg, entered on the way)."""
        return self.is_entity_configured(self.config["ev_car"]["entity_ids"]["location_entity_id"]) and not self.car_seen_home()

    def update_trip_away(self) -> None:
        """Before every plan: the remembered trip ends at its homecoming, or when the car is seen home after it was away."""
        trip = self.trip_away
        if not trip:
            return
        if self.now() >= trip["homecoming"]:
            self._set_trip_away(None)
            return
        home = self.car_seen_home()
        if not home and not trip["left"]:
            self._set_trip_away({**trip, "left": True})
        elif home and trip["left"]:
            _LOGGER.info("The car is home again before the trip's homecoming %s: planned as at home", trip["homecoming"])
            self._set_trip_away(None)

    def away_on_remembered_trip(self, moment: datetime.datetime) -> bool:
        """The car is away on the remembered trip at moment. One that has not left yet (or never does) counts as at home
        while it is seen there."""
        trip = self.trip_away
        if not trip or not trip["departure"] <= moment < trip["homecoming"]:
            return False
        if "trip_away_counts" not in self._job_cache:
            self._job_cache["trip_away_counts"] = self.now() < trip["homecoming"] and (trip["left"] or not self.car_seen_home())
        return self._job_cache["trip_away_counts"]

    def restore_trip_away(self, saved) -> None:
        valid = (
            isinstance(saved, dict) and isinstance(saved.get("departure"), datetime.datetime)
            and isinstance(saved.get("homecoming"), datetime.datetime) and isinstance(saved.get("left"), bool)
        )
        self.trip_away = {key: saved[key] for key in ("departure", "homecoming", "left")} if valid else None

    def trips_set_together(self, reset: bool = False, before: dict | None = None) -> None:
        """The AI control tool's trip change, run after the coordinator stored the fields (coordinator/events.py
        async_store_trip_fields). This job writes no trip setting: a value that the user sets while the job waits is kept, and a
        clear does not wipe a new trip. reset: the trip was cleared, and before is the trip as it was then (its trip days come from it)."""
        if reset:
            self._set_trip_away(None)  # by the user: the trip is off, also one the plan still remembers
        else:
            value = self.get_trip_date_time()
            away = self.trip_away
            if away and isinstance(value, datetime.datetime) and away["departure"] < value < away["homecoming"] and value > self.now() \
                    and not self._location_says_away():
                self._set_trip_away(None)  # no new departure while still on the old trip: the car is back before it
        self.last_trip_change_datetime = self.now()
        self.record_trip_days(before if reset else None)

    def trips_changed(self, key: str, value) -> None:
        """state_trigger_ev_trips: trip percentage and range exclude each other."""
        if key == "trip_charge_procent":
            if value is None:
                return
            if self.get_trip_target_level() != 0.0:
                self.set_setting("trip_range_needed", 0.0)
        elif key == "trip_range_needed":
            if value is None:
                return
            if self.get_trip_range() != 0.0:
                self.set_setting("trip_charge_procent", 0.0)
        elif key == "trip_date_time":
            value = value if value is not None else reset_datetime()
            away = self.trip_away
            if away and away["departure"] < value < away["homecoming"] and value > self.now() and not self._location_says_away():
                self._set_trip_away(None)  # no new departure while still on the old trip: the car is back before it
            homecoming = self.get_trip_homecoming_date_time()
            if value != reset_datetime() and (homecoming == reset_datetime() or homecoming < value):
                self.set_setting("trip_homecoming_date_time", self.end_of_day(value))
        elif key == "trip_homecoming_date_time":
            value = value if value is not None else reset_datetime()
            trip = self.get_trip_date_time()
            if value != reset_datetime() and (trip == reset_datetime() or trip > value):
                self.set_setting("trip_date_time", value - datetime.timedelta(hours=1))
        elif key == "trip_reset":
            self._set_trip_away(None)  # by the user: the trip is off, also one the plan still remembers
            self.trip_reset()
        self.last_trip_change_datetime = self.now()
        self.record_trip_days()

    def startup(self, databases: dict, odometer_history: dict | None = None) -> dict:
        """Load the databases and the runtime state and calculate the first plan."""
        t = self.t
        runtime = databases.get("runtime") or {}
        for key, value in (runtime.get("sensors") or {}).items():
            self.sensor_states.setdefault(key, value)
        full_charge_99_since = runtime.get("full_charge_99_since")
        self.full_charge_99_since = full_charge_99_since if isinstance(full_charge_99_since, datetime.datetime) else None
        if runtime.get("last_battery_level_attributes"):
            self.sensor_attrs.setdefault("drive_efficiency_last_battery_level", {}).update(runtime["last_battery_level_attributes"])
        if isinstance(runtime.get("charging_loss"), (int, float)):
            self.config["charger"]["charging_loss"] = runtime["charging_loss"]
        self.daily_odometer = {str(date): float(value) for date, value in (runtime.get("daily_odometer") or {}).items()}
        self.trip_days = {date for date in (runtime.get("trip_days") or []) if isinstance(date, str)}
        self.restore_trip_away(runtime.get("trip_away"))
        self.restore_departure_notices(runtime.get("departure_notices"))
        self.restore_sent_notices(runtime.get("sent_notices"))
        self.restore_hour_choices(runtime.get("hour_choices"))  # the hours that are not over (control/hour_choices.py)
        self.live_status_restore(runtime.get("live_status"))
        self.curtailment_restore(runtime.get("curtailment"))  # the day's cost and failures: a restart does not give the day's limit back
        # a preheating that runs is only stopped, never started again (control/preheat.py); published also when there is none
        self.restore_preheat(runtime.get("preheat"))
        plugged = runtime.get("charger_plugged")
        self.charger_plugged = plugged if isinstance(plugged, bool) else None
        self.charger_was_away = runtime.get("charger_was_away") is True
        self.unbooked_sessions_load(runtime.get("unbooked_sessions"))
        self.charger_meter_load(runtime.get("charger_meter"))  # which kWh meter the history counts from (charger_meter.py)
        self.charger_meter_unit_load(runtime.get("charger_meter_unit"))  # and the unit it was read in
        self.charger_meter_raw_load(runtime.get("charger_meter_raw"))  # and the entries counted in Wh before it was read
        self.connection_kwh_load(runtime.get("connection_kwh"))  # the count of the kWh per charge limit (connection_kwh.py)
        self.blocks_ledger_load(runtime.get("blocks_ledger"))  # what fewer charging blocks have cost so far (planner/blocks.py)
        self.charge_breaks_load(runtime.get("charge_breaks"))  # the unplugs that end a charge (history/this_charge.py)
        cable = runtime.get("charge_cable_in")
        self.charge_cable_in = cable if isinstance(cable, bool) else None
        self.charge_left = runtime.get("charge_left") is True
        anchor = runtime.get("virtual_charge_anchor")
        # meter None: unplugged, the next charge counts from the meter then
        valid = isinstance(anchor, dict) and all(
            (key == "meter" and anchor.get(key, 0) is None)
            or (isinstance(anchor.get(key), (int, float)) and not isinstance(anchor.get(key), bool) and math.isfinite(anchor[key]))
            for key in ("meter", "level", "base")
        )
        self.virtual_charge_anchor = {key: None if anchor[key] is None else float(anchor[key]) for key in ("meter", "level", "base")} if valid else None
        if (measurement := runtime.get("charging_loss_measurement")) and self.is_calculating_charging_loss():
            # a measurement in progress survives a restart or reload
            self.charging_loss_car_begin_battery_level = measurement.get("car_begin_battery_level", 0.0)
            self.charging_loss_car_begin_kwh = measurement.get("car_begin_kwh", 0.0)
            self.charging_loss_charger_begin_kwh = measurement.get("charger_begin_kwh", 0.0)
            self.charging_loss_charging_completed = bool(measurement.get("charging_completed"))
        for key in ("kwh_charged_by_solar",):
            if self.sensor_states.get(key) is None:
                self.sensor_states[key] = 0.0
            self._changed_sensors.add(key)
        self._changed_sensors.add("last_full_charge")
        if self.public_charging_configured:
            # startup_public_charging_session_done (without the car's location no session is restored: no entity to enter its cost)
            self.sensor_states["public_charging_session_done"] = runtime.get("public_charging_session_done") or "off"
            self.public_charging_sessions = list(runtime.get("public_charging_session") or [])
            finished = self.finished_public_charging_sessions()
            if self.sensor_states["public_charging_session_done"] == "on" and not finished:
                self.sensor_states["public_charging_session_done"] = "off"
            # only the sessions waiting for their cost; one still charging has no end level or time yet
            if finished:
                self.sensor_attrs.setdefault("public_charging_session_done", {})["public_charging_session"] = [dict(s) for s in finished]
            self._changed_sensors.add("public_charging_session_done")

        self.set_charging_rule(f"📟{t('ui.startup.setting_entities')}")
        self.set_entity_friendlynames()
        self.emoji_description()
        self.set_default_entity_states()
        self._publish_charger_action()

        self.set_charging_rule(f"📟{t('ui.startup.loading_db')}")
        self.load_power_values_db(databases.get("power_values"))
        self.note_charger_meter()  # judged again from the stored hours: a restart does not wait an hour for the repair
        self.load_solar_available_db(databases.get("solar_available"))
        # the economy first: its kept tariff days are what the first grid price read after a restart needs (lost tariffs)
        self.load_economy_db(databases.get("economy"))
        # ev.py loaded the price history before the price provider existed
        provider, self.price_provider = self.price_provider, None
        try:
            self.load_kwh_prices(databases.get("kwh_avg_prices"))
        finally:
            self.price_provider = provider
        self.load_drive_efficiency(databases.get("drive_efficiency"))
        self.load_km_kwh_efficiency(databases.get("km_kwh_efficiency"))

        self.update_grid_prices()
        self.load_charging_history(databases.get("charging_history"), odometer_history)
        self.update_learned_distances()
        self.load_charging_loss_db(databases.get("charging_loss"))
        if self.charger_meter_changed_at_start:
            self.drop_virtual_charge_power()  # the stored waiting measurements counted the old meter (loaded just above)
        self.update_learned_workplan()
        self.publish_economy()
        self.load_what_if()
        self.load_what_if_settings()
        self.load_what_if_no_solar()
        self.publish_what_if_solar()
        self.load_analysis_db(databases.get("analysis"))
        if self.imported_history():  # they are kept with the analysis, which is loaded after the history and the months were made
            self.run_step("at the start: the imported charges", self.show_imported_history)
        self.run_step("at the start: the company car's months", self.start_company_car)
        self.publish_analysis()
        self.publish_charging_loss_model()
        self.publish_soc_power_model()

        # only what is shown: none of it may keep the first plan from being made (control/fail_safe.py)
        info: dict = {}
        for name, step in (
            ("the share charged by the sun", self.solar_charged_percentage),
            ("the check for a full car", self.is_battery_fully_charged),
            ("the estimated range", self.set_estimated_range),
            ("the simulated battery level", self.publish_simulated_battery_level),
            ("the price of a kWh", lambda: self.calc_kwh_price(self.now().minute, update_entities=True)),
            ("the table of the solar steps", self._publish_amps_table),
            ("the configuration for the log", lambda: info.update(self._startup_info())),
            ("old charges counted in Wh", self.note_wh_history),
        ):
            self.run_step(f"at the start: {name}", step)
        _LOGGER.info(
            "Loaded databases: charging history %s entries, price history %s days, drive efficiency %s drives",
            len(self.charging_history_db), len(self.kwh_avg_prices_db.get("mean", [])), len(self.drive_efficiency_db),
        )

        self.set_charging_rule(f"📟{t('ui.startup.calc_charging_plan')}")
        # same order as the tasks startup() created
        self.charge_if_needed()
        self.run_step("at the start: the preheating", self.preheat_ev)
        self.run_step("at the start: the charge going on", self.publish_this_charge)
        try:
            self.drive_efficiency_save_car_stats(bootup=True)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("drive_efficiency_save_car_stats(bootup=True) failed: %s %s", err, type(err))
        self.append_overview_output(f"📟{self.title} started")
        # save everything once, so databases imported from the PyScript YAML files are kept
        self._dirty.update(DB_NAMES)
        return info

    def _publish_amps_table(self) -> None:
        """The solar steps table shown in the help text of the solar charging switch (dashboard, Settings)."""
        if amps_table := self.charging_amps_table():
            self.set_state("charging_amps_table", amps_table)

    def _startup_info(self) -> dict:
        distance_per_percent = self.distance_per_percentage()
        return {
            "charger_configured": self.is_charger_configured(),
            "ev_configured": self.is_ev_configured(),
            "solar_configured": self.is_solar_configured(),
            "powerwall_configured": self.is_powerwall_configured(),
            "range": self.battery_range(),
            "battery_level": self.battery_level(),
            "distance_per_percentage": distance_per_percent,
            "estimated_range": self.battery_level() * distance_per_percent,
            "amps_report": self.charging_amps_report(),
        }

    def cron(self) -> None:
        """triggers_charge_if_needed (time trigger every cron_interval minutes)."""
        self.run_step("the price of a kWh before the plan", lambda: self.calc_kwh_price(self.now().minute, update_entities=True))
        # before the cron changes the current or counts the virtual level on: it measures the interval that just ended
        self.run_step("the measured charging power before the plan", self.record_virtual_charge_power)
        self.run_step("the company car's new month", self.company_car_new_month)
        self.charge_trigger()

    def charge_trigger(self, var_name: str | None = None, force: bool = False) -> bool | None:
        """triggers_charge_if_needed for the cron and the enforce/manual/charging loss entities.

        force: plan again although the plan hash did not change (the end of the charger test).
        Returns True when the plan was made, False when it failed (charge_if_needed sets the charger to max and charger_mode to
        "error" then; it does not raise, so the job's result has no error). None only while the charger test holds the plan."""
        if self.charger_hold_active():
            # the test of the automation holds the current: no restart of the charger, no "charging without a rule"
            self._charger_test_publish()
            return
        # a failure here must not keep the plan from running: the car would stay at its old current, with a heartbeat that looks well
        self.run_step("the look at the charger before the plan", self._look_at_charger)
        force = force or var_name == "enforce_planning"
        self.charge_if_needed(force_recalculate=force)
        plan_ok = self.charger_mode != "error" and not self.plan_failed
        for name, step in (
            ("the check for a full car", self.is_battery_fully_charged),
            # from the stored plan, also when the plan hash skipped the calculation
            ("the departure notifications", self.notify_departure_readiness),
            ("the other notifications", self.notify_notices),
            ("the live notification", self.notify_live_status),
            ("the departure in the analysis", lambda: self.analysis_check_departure() if self.is_ev_configured() else None),
            ("the estimated range", self.set_estimated_range),
            ("the simulated battery level", self.publish_simulated_battery_level),
            ("the charge going on", self.publish_this_charge),
        ):
            self.run_step(f"after the plan: {name}", step)
        return plan_ok

    def _look_at_charger(self) -> None:
        if self.is_charging():
            self.wake_up_ev()
            if not self.is_ev_configured():
                self.charging_power_to_emulated_battery_level()

    def recalculate(self) -> None:
        """A setting changed: recalculate the plan (forced, the plan hash ignores most settings)."""
        self.charge_if_needed(force_recalculate=True)
        self.set_estimated_range()
        self.publish_simulated_battery_level()
        # use_measured_charging_loss may have changed what the plan uses
        self.publish_charging_loss_model()
        self.publish_economy()
        self.run_step("after a changed setting: the charge going on", self.publish_this_charge)

    def hour_end(self) -> None:
        """cron_hour_end (minute 59)."""
        local_energy = self.local_energy_available(period=60, without_all_exclusion=True, solar_only=True)
        power_values = self.power_values(period=60)
        if not power_values.get(ESTIMATED_KEY):
            # a charger counted with its most is no measurement: the solar forecast must not learn it either
            self.solar_available_append_to_db(local_energy)
        self.power_values_to_db(power_values)
        self.note_charger_meter()
        self.stop_current_charging_session()
        self.run_step("at the end of the hour: the charge going on", self.publish_this_charge)
        self.run_step("at the end of the hour: old charges counted in Wh", self.note_wh_history)
        self.kwh_charged_by_solar()
        self.solar_charged_percentage()
        self.record_daily_odometer()
        self.update_learned_workplan()
        self.analysis_record_planned()
        self.forecast_backtest_update()
        self.analysis_record_prices()
        self.economy_store_prices()

    _prices_before = None  # the stored price maps before the snapshot of a scheduled read (engine.run_job, in the worker)

    def _copy_price_maps(self) -> dict | None:
        """A copy of the stored price maps, None when they cannot be read: the read then counts as a change (never stops it)."""
        try:
            return {name: dict(prices) for name, prices in price_maps(self.price_provider).items()} if self.price_provider else None
        except Exception:  # noqa: BLE001
            _LOGGER.debug("The stored prices are not compared", exc_info=True)
            return None

    def price_update(self) -> bool:
        """The scheduled read (coordinator/events.py), run in the worker under the job lock. False only when the stored prices were
        the same before and after it; a comparison that fails counts as changed (the plan is made again, and it plans nothing that
        did not change)."""
        before, self._prices_before = self._prices_before, None
        self.update_grid_prices()
        if before is None or self.price_provider is None:
            return True
        try:
            return price_maps_verdict(before, self._copy_price_maps() or {}, self.current_hour()) != "same"
        except Exception:  # noqa: BLE001
            _LOGGER.debug("The prices after the read are not compared", exc_info=True)
            return True

    def price_trial(self) -> str:
        """A price entity's data changed (coordinator/events.py). The snapshot of this job is judged on a provider of its own, before
        anything is stored: the engine's provider and caches are not touched unless a map's hourly prices changed and no hour was lost
        (price_maps_verdict; the hours of the provider's stored maps, so the stored prices are never replaced by partial ones). Then
        the real read runs on the same snapshot (update_grid_prices, as price_update does) and the answer is "changed"; otherwise the
        answer is "same" or "worse" and nothing is stored. The trial logs nothing of the provider's own, and the module state it
        touches is put back (isolated_interval_state)."""
        if self._snap.price_data is None or self.price_provider is None:
            return "worse"
        # a tariff value that went missing (e.g. a sell tariff sensor) is not stored; an Energi Data Service sensor that lost its
        # tariffs in its attributes is judged on its corrected prices below (set_known_tariff_days), not refused
        if self.price_provider.tariff_values_missing(self._snap.price_data):
            return "worse"
        trial = create_price_provider(self.config)
        quiet = _quiet_price_logs()
        try:
            with isolated_interval_state():
                trial.set_now(self._snap.now, self._snap.tz)
                trial.set_snapshot(self._snap.price_data)
                trial.set_known_tariff_days(self.known_tariff_days())  # the same kept tariffs as the scheduled read: a lost tariff is priced with them
                trial.set_tariff_memory(self.tariff_memory, record=False)  # the same good reads; the trial records none
                trial.update_prices()
                # a provider that failed is judged by what it lost, not by failing: a dead backup that gave no stored hour changes
                # nothing, a dead main provider loses its hours ("worse")
                verdict = price_maps_verdict(price_maps(self.price_provider), price_maps(trial), self.current_hour())
        except Exception:  # noqa: BLE001 - a trial that fails is no change: the scheduled read goes on as before
            _LOGGER.debug("The price trial failed", exc_info=True)
            return "worse"
        finally:
            _restore_price_logs(quiet)
        if verdict != "changed":
            return verdict
        self.price_provider.set_snapshot(self._snap.price_data)
        self.update_grid_prices()
        return "changed"

    def append_prices(self) -> None:
        self.append_kwh_prices()

    def charger_status_changed(self, value, old_value) -> str | None:
        try:
            return self._charger_status_changed(value, old_value)
        finally:
            self.run_step("after the charger's status: the charge going on", self.publish_this_charge)

    def _charger_status_changed(self, value, old_value) -> str | None:
        """state_trigger_charger_port, first part. Returns 'wait' when the coordinator
        should wait for the car (odometer/battery level) and then call charger_connected."""
        if self.charger_plugged is None:
            # only to start from: a plan may have seen the new status already, and the old one must not undo that
            self.track_charger_plugged(old_value)
        unplugged = self.track_charger_plugged(value)
        if old_value in ENTITY_UNAVAILABLE_STATES or value in ENTITY_UNAVAILABLE_STATES:
            if unplugged:
                # an unplug across unavailable: no charger_unplugged follows, the car drives (control/preheat.py)
                self.preheat_unplugged()
            return None
        if (value in CHARGER_NOT_READY_STATUS or old_value in CHARGER_NOT_READY_STATUS) and self._charger_restart_disabling():
            # a charger the restart (is_charging) disabled may report off or disconnected: not an unplug and a plug-in,
            # which would end the economy window and turn the manual and forced charging off. An unplug that is still so
            # when the restart has settled is handled then (is_charging)
            _LOGGER.info("Charger status changed from %s to %s during a restart of the charger: not an unplug yet", old_value, value)
            self._charger_restart_unplug_pending = value in CHARGER_NOT_READY_STATUS
            if value in CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS and not self.restarting_charger:
                # enabled again and ready: the plan publishes its action now, not an interval later
                self.charge_if_needed()
            return None
        _LOGGER.info("Charger port status changed from %s to %s", old_value, value)
        # plugged in: from no car to any state that shows one (a charger can go from unplugged to charging, or to done, without
        # a state of its own in between, e.g. Peblar and Tesla Wall Connector)
        if value in CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_PLUGGED_UNKNOWN_STATUS and old_value in CHARGER_NOT_READY_STATUS:
            self.charger_restart_unplugged()  # it was unplugged: a restart begins again
            self._always_full = self._always_offered = None  # Always charge looks at the car now plugged in from the start
            self.economy_plugged_in()
            # the manual charging is not turned off here: it is turned off at the unplug (track_charger_plugged), so it can
            # be turned on before a guest plugs in
            self.set_setting("forced_charging_daily_battery_level", False)
            if self.charger_action == "stop":
                # a charger (Easee) resets its own current limit at the plug-in, so the car may charge although the plan says
                # stop, and an unchanged stop never reaches the charger automation: ask for it again now, not minutes later
                # when charging without a rule is seen. The plan's next decision may charge: it follows at once for a car at
                # home (charger_connected), else at the next cron
                self.stop_charging(force=True)
            self.wake_up_ev()
            self.notify_set_battery_level()
            return "wait"
        if value in CHARGER_NOT_READY_STATUS:
            self.charger_unplugged(value)
            return None
        if not self.is_ev_home():
            return None
        if old_value in CHARGER_CHARGING_STATUS and value in CHARGER_COMPLETED_STATUS:
            # hour_end ends CJP's session at minute 59 until the next cron: done while CJP still asks for charge counts too
            asked = self.charger_action == "charge" and not self.charger_hold_active()
            if not self.is_ev_configured() and not self.charger_guest() and (self.current_charging_session["start"] or asked):
                full, learn = self.judge_virtual_charge_done()
                if learn:
                    self.complete_virtual_charge_power()
                if self.current_charging_session["start"]:
                    self.stop_current_charging_session()
                if full:
                    self.set_setting("battery_level", self.get_completed_battery_level())
        return None

    def track_charger_plugged(self, status) -> bool:
        """Remember whether the charger last showed something plugged in, and turn the manual charging off when it goes
        from that to unplugged, whatever car it was (the own car or a guest's). Only a status that surely says one of the
        two counts: an unplug across unavailable or a restart of Home Assistant is seen at the next known status, and a
        switch turned on while nothing is plugged in stays on. True when it saw an unplug (the caller ends the preheating
        when no charger_unplugged follows: that one reads it for the drive statistics first)."""
        if status in CHARGER_NOT_READY_STATUS:
            plugged = False
        elif status in CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_PLUGGED_UNKNOWN_STATUS:
            plugged = True
        else:
            return False
        if not self.is_entity_configured(self.config["charger"]["entity_ids"]["status_entity_id"]):
            return False
        if status in CHARGER_CHARGING_STATUS:
            self.note_charging_offered(seen=True)
        # a charger the restart (is_charging) disabled may report off or disconnected: not an unplug
        if plugged == self.charger_plugged or (not plugged and self._charger_restart_disabling()):
            return False
        unplugged = bool(self.charger_plugged and not plugged)
        if unplugged:
            self.drop_virtual_charge_power()  # also an unplug across unavailable or a restart
            self.set_setting("allow_manual_charging_now", False)
            self.set_setting("allow_manual_charging_solar", False)
            # really unplugged, not another car taking a shared charger
            if self._out is not None and self._snap is not None and not self._snap.charger_away:
                self._out.charger_unplugged = True
        self.charger_plugged = plugged
        if plugged:
            self.count_connection_kwh()  # the count of the kWh per charge limit starts here (connection_kwh.py)
        else:
            self.end_connection_kwh()
            self.run_step("noting the end of a charge", self.note_charge_break)  # the next energy is another one (history/this_charge.py)
            self._live_set(done=False)  # the next plug-in may start the live notification again, also when it comes between two plans
        self.mark_dirty("runtime")
        return unplugged

    def charger_unplugged(self, value) -> None:
        """The charger's status went to off/disconnected (charger_status_changed, or is_charging for one seen during a
        restart of the charger)."""
        # the charger is at home: the connection window ends wherever the car says it is
        self.economy_unplugged()
        # a restart of a charger that did not start begins again, also when it is plugged in before the next cron
        self.charger_restart_unplugged()
        self.virtual_charge_unplugged()
        if not self.is_ev_home():
            self.preheat_unplugged()
            return
        self.stop_current_charging_session()
        # what the meter shows after the last entry belongs to this connection: booked now, not into the next one
        self.book_unbooked_charging(force=True)
        self.wake_up_ev()
        if not self.charger_guest():
            self.power_connected_trigger(value)

    def charger_connected(self, value) -> None:
        """state_trigger_charger_port, after waiting for the car."""
        if not self.is_ev_home():
            return
        if not self.charger_guest():  # a guest's plug-in is not this car's: no drive is closed, no battery level asked
            self.power_connected_trigger(value)
        self.run_step("the level at homecoming", self.departure_homecoming)  # before the charging begins
        self.charge_if_needed()

    def power_connected_trigger(self, value, from_car: bool = False) -> None:
        """from_car: the car's own port or cable told it; while the charger still shows the car plugged in that is no unplug
        for the preheating (a wrong one would leave its climate running), the charger's own unplug ends it."""
        self.drive_efficiency(str(value))
        if str(value).lower() in EV_UNPLUGGED_STATES + CHARGER_NOT_READY_STATUS and not (from_car and self.charger_plugged is True):
            # it drives: the preheating ends without a stop, after the drive statistics read their flag (control/preheat.py)
            self.preheat_unplugged()
        self.notify_battery_under_daily_battery_level()

    def notify_set_battery_level(self) -> None:
        if self.charger_guest():
            return
        if self.battery_simulation_enabled:
            self.notify_check_battery_level()
            return
        if self.is_ev_configured() or self.battery_level() != 0.0:
            return
        data = {"actions": [{"action": "URI", "title": self.t("ui.notify_set_battery_level.action"), "uri": f"entityId:{self.own_entity_id('number', 'battery_level')}"}]}
        self.my_notify(self.t("ui.notify_set_battery_level.message"), title=f"{self.title} {self.t('ui.notify_set_battery_level.title')}", data=data, always=True)

    def notify_check_battery_level(self) -> None:
        """Plugged in with the simulation: the car's level can be behind, ask if it matches the car's display."""
        level = self.battery_level()
        if level <= 0.0:
            return
        data = {"actions": [{"action": "URI", "title": self.t("ui.notify_check_battery_level.action"), "uri": f"entityId:{self.own_entity_id('number', 'battery_level')}"}]}
        self.my_notify(
            self.t("ui.notify_check_battery_level.message", battery_level=round(level)),
            title=f"{self.title} {self.t('ui.notify_check_battery_level.title')}",
            data=data,
            always=True,
        )

    def notify_battery_under_daily_battery_level(self) -> None:
        # not with Do not charge: the forced charging it offers would charge nothing
        if self.charging_method() == CHARGING_METHOD_OFF or not self.ready_to_charge():
            return
        if self.battery_level() < self.get_min_daily_battery_level() and self.battery_level() != 0.0:
            data = {"actions": [{"action": "URI", "title": self.t("ui.notify_battery_under_daily_battery_level.action"), "uri": f"entityId:{self.own_entity_id('switch', 'forced_charging_daily_battery_level')}"}]}
            # not always=True: the charger status and the car's port/cable both report the same plug-in
            self.my_notify(
                f"{self.t('ui.notify_battery_under_daily_battery_level.message')}\n{self.t('ui.notify_battery_under_daily_battery_level.no_charge_expensive_hours')}",
                title=f"{self.title} {self.t('ui.notify_battery_under_daily_battery_level.title')}",
                data=data,
            )

    def charger_cable_changed(self, value, old_value) -> None:
        """state_trigger_charger_cable_connected (charger without a status entity)."""
        self.run_step("after the charger's cable: the charge going on", self.publish_this_charge)
        if not self.is_ev_configured() or old_value in ENTITY_UNAVAILABLE_STATES or value in ENTITY_UNAVAILABLE_STATES:
            return
        _LOGGER.info("Charger cable connected changed from %s to %s", old_value, value)
        self.wake_up_ev()
        ids = self.config["ev_car"]["entity_ids"]
        if not self.is_entity_configured(ids["charge_port_door_entity_id"]) and not self.is_entity_configured(ids["charge_cable_entity_id"]):
            self.power_connected_trigger(value)

    def ev_port_changed(self, value, old_value) -> None:
        """state_trigger_ev_charger_port / _cable."""
        self.run_step("after the car's cable: the charge going on", self.publish_this_charge)
        if old_value in ENTITY_UNAVAILABLE_STATES or value in ENTITY_UNAVAILABLE_STATES:
            return
        _LOGGER.info("Ev charge port/cable changed from %s to %s", old_value, value)
        self.power_connected_trigger(value, from_car=True)
        if self.public_charging_configured:
            self.public_charging_session(value)

    def emulated_battery_level_changed(self, value, old_value) -> None:
        try:
            old_value = float(old_value)
            value = float(value)
        except (TypeError, ValueError):
            return
        if old_value == 0.0 and value > 0.0:
            self.power_connected_trigger("on")

    def public_charging_cost_changed(self, value) -> str | None:
        """state_trigger_public_charging_session_cost. 'add' = wait 60 s and add to history."""
        if value is None or value == 0.0:
            return None
        if not self.get_public_charging_session_done() or not self.finished_public_charging_sessions() or value == -2.0:
            self.set_setting("public_charging_session_cost", 0.0)
            return None
        return "add"

    def add_public_charging_session(self) -> None:
        self.public_charging_session("add_to_history")
