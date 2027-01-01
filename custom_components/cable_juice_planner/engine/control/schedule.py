"""Deciding whether to charge right now."""
from __future__ import annotations

import datetime
import logging

from ...const import (
    CHARGER_CHARGING_STATUS,
    CHARGER_COMPLETED_STATUS,
    CHARGING_METHOD_ALWAYS,
    CHARGING_METHOD_OFF,
    CHARGER_HELD_STATUS,
    CHARGER_NOT_READY_STATUS,
    CHARGER_PLUGGED_UNKNOWN_STATUS,
    CHARGER_READY_STATUS,
    CHARGING_ALLOWED_AFTER_GOTO_TIME,
    ENTITY_UNAVAILABLE_STATES,
    EV_PLUGGED_STATES,
    POWERWALL_DISCHARGING_TRIGGER,
    normalize_state,
)
from ...utils.formatting import emoji_parse
from ...utils.helpers import date_to_string, minutes_between, reset_datetime, round_up
from ...utils.power import power_to_w, power_unit_known
from ...prices.intervals import naive_timestamp, price_interval_at
from ..planner.hour_rules import BLOCKED, CHARGE, QUIET
from .fail_safe import FAIL_SAFE

_LOGGER = logging.getLogger(__name__)

# restarts of a charger that does not charge before is_charging gives up
CHARGER_MAX_RESTARTS = 3
# minutes after the test of the charger automation released the charger: a charger that does not follow the plan then is
# not noted (it may still charge from the test)
NOT_FOLLOWING_AFTER_TEST = 60


class ControlSchedule:
    """Deciding whether to charge right now."""

    # Always charge has stopped because the car is full: (the level then or None, the limit then). Runtime state
    _always_full: tuple[float | None, float] | None = None
    # Always charge is offering current: (since when, the limit then). Runtime state
    _always_offered: tuple[datetime.datetime, float] | None = None
    # the last charge_if_needed failed, also when the mode is not "error" (the kWh per charge limit is reached). Runtime state
    plan_failed = False

    def always_charge_is_full(self, limit: float, charger_status: str) -> bool:
        """Always charge: whether the car is full, so no current is given: at the limit (a virtual battery level counts only to
        just under the level it is done at, so that is its limit too), or the charger reports it is done after current has been
        offered for two intervals (at least 10 minutes, a status from the cloud is slow) and the charger's power does not show
        that it charges. "Done" alone says nothing: many chargers keep saying it after CJP's own stop, also when
        the limit has been raised or the level has fallen, and a car with a lower limit of its own says it before CJP's limit
        reaches it. An unknown level is not full by itself. Once full it stays so until the level has fallen 2 % under where
        it stopped, or the limit is raised (a trip), so a car that drops a little, or a charger that goes back to waiting, is
        not started again on every run."""
        level = self.battery_level(unknown=None)
        stop_at = limit if self.is_ev_configured() else min(limit, self.get_completed_battery_level() - 1.0)
        if self._always_full is not None:
            full_level, full_limit = self._always_full
            raised = stop_at > full_limit + 0.5
            dropped = level is not None and full_level is not None and level < min(full_level, stop_at) - 2.0
            if not raised and not dropped:
                return True
            self._always_full = None
        # the time runs only while current really is offered: not after a published stop (load balancing at 0 A, a restart of
        # the charger, the test of the automation), and anew from a higher limit
        if self._always_offered is not None and (self.charger_action != "charge" or self.restarting_charger or stop_at > self._always_offered[1] + 0.5):
            self._always_offered = None
        done = False
        if charger_status in CHARGER_COMPLETED_STATUS and self._always_offered is not None:
            minutes = self._minutes_since(self._always_offered[0])
            done = minutes is not None and round(minutes) >= max(self.config["cron_interval"] * 2, 10) and self._charger_power_idle() is not False
        if (level is not None and level >= stop_at - 0.05) or done:
            self._always_full = (level, stop_at)
            self._always_offered = None
            return True
        if self._always_offered is None:
            self._always_offered = (self.now(), stop_at)
        return False

    def ev_power_connected(self) -> bool:
        if not self.is_ev_configured():
            return True
        ids = self.config["ev_car"]["entity_ids"]
        if not self.is_entity_configured(ids["charge_cable_entity_id"]) and not self.is_entity_configured(ids["charge_port_door_entity_id"]):
            return True
        return self.get_state(ids["charge_cable_entity_id"]) in EV_PLUGGED_STATES or self.get_state(ids["charge_port_door_entity_id"]) in EV_PLUGGED_STATES

    def charging_off_idle(self) -> bool:
        """Do not charge with nothing started by hand (manual charging, the charging loss measurement): the charger is not
        turned on and the car is not woken for a charge that will not happen."""
        return self.charging_method() == CHARGING_METHOD_OFF and not (
            self.manual_charging_enabled() or self.manual_charging_solar_enabled() or self.is_calculating_charging_loss()
        )

    def reset_unplugged_virtual_battery_level(self) -> None:
        """A virtual battery level (a car without a car integration) counts from zero again after an unplug. Not for a charger
        the restart (is_charging) disabled: it may report off, and it was not unplugged."""
        if self.is_ev_configured() or float(self.number_state("battery_level", error_state=0.0)) == 0.0 or self._charger_restart_disabling():
            return
        if not self.is_shadow:
            _LOGGER.info("Reseting battery level to 0.0")
        self.set_setting("battery_level", 0.0)
        self.virtual_charge_level_cleared()
        self.drop_virtual_charge_power()

    def always_trip_level(self) -> float:
        """Always charge: the level a planned trip needs, only close to its departure (the time the part above the max
        recommended level takes at full power, plus the buffer before a departure), so the battery is not held high for days.
        Also for a car still plugged in shortly after the departure. 0.0 without such a trip."""
        max_level = self.get_max_recommended_charge_limit_battery_level()
        level = 0.0
        for key, day in self.charging_plan.items():
            if not isinstance(key, int) or not day["trip"] or (day["trip_homecoming"] and self.now() >= day["trip_homecoming"]):
                continue
            needed = day["trip_battery_level_needed"] + day["trip_battery_level_above_max"]
            extra_kwh = self.percentage_to_kwh(max(needed - max_level, 0.0), include_charging_loss=True)
            lead = (extra_kwh / max(self.max_kwh_charging, 0.1) + self.departure_buffer_hours()) * 60
            if CHARGING_ALLOWED_AFTER_GOTO_TIME <= minutes_between(self.now(), day["trip_goto"]) <= lead:
                level = max(level, needed)
        return level

    def planned_hour_level(self, charge_hour, hour_data) -> float:
        """The level a planned period charges to. The booked level is the grid's: the sun of the rest of the period charges
        the car too, and must not make it stop before the grid's part is in. The sun lifts it no higher than the max
        recommended level, a trip's hour than today's planned top, a full charge than 100 %."""
        grid_level = self.battery_level() + hour_data["battery_level"]
        left = (self.price_period_end(charge_hour) - self.charge_plan_start(charge_hour)).total_seconds() / 3600
        sun_level = self.kwh_to_percentage(self.period_solar_kwh(charge_hour, left), include_charging_loss=True)
        top = self.get_max_recommended_charge_limit_battery_level()
        if hour_data.get("battery_health"):
            top = 100.0
        elif "trip" in hour_data:
            top = max(top, self.charge_hours["max_charging_level_today"])
        return max(grid_level, min(grid_level + sun_level, top))

    def ready_to_charge(self):  # noqa: C901
        charger = self.config["charger"]["entity_ids"]

        def entity_unavailable(entity_id):
            return True if self.is_entity_configured(entity_id) and not self.is_entity_available(entity_id) else None

        if entity_unavailable(charger["status_entity_id"]) or entity_unavailable(charger["enabled_entity_id"]):
            return None

        charger_status = self.get_state(charger["status_entity_id"], error_state="connected")
        charger_enabled = self.get_state(charger["enabled_entity_id"], error_state="off") if self.is_entity_configured(charger["enabled_entity_id"]) else "on"
        idle_off = self.charging_off_idle()
        if charger_enabled != "on" and not self.restarting_charger and not idle_off:
            # not while is_charging has disabled it for a restart: it enables it again itself a cron interval later
            if not self.is_shadow:
                _LOGGER.warning("Charger was off, turning it on")
            self.start_charging(["enabled"])

        if charger_status in CHARGER_NOT_READY_STATUS:
            _LOGGER.debug("Charger cable disconnected")
            self.set_charging_rule(self.t("ui.ready_to_charge.cable_disconnected"))
            self.reset_unplugged_virtual_battery_level()
            return None
        if self.manual_charging_enabled() or self.manual_charging_solar_enabled():
            return True
        if self.is_ev_configured():
            ids = self.config["ev_car"]["entity_ids"]
            ev_charger_connector = self.get_state(ids["charge_cable_entity_id"], error_state="on") if self.is_entity_configured(ids["charge_cable_entity_id"]) else "not_configured"
            if not self.is_ev_home():
                # a car that is away is never woken: not with the cable unplugged, whatever the charger status says (a status
                # that is not known is not "unplugged"), nor with the port closed or an entity unavailable
                _LOGGER.debug("To long away from home")
                # the status only counts when there is a status entity (without one it reads "connected")
                status_plugged = self.is_entity_configured(charger["status_entity_id"]) and charger_status in CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS + CHARGER_COMPLETED_STATUS + CHARGER_PLUGGED_UNKNOWN_STATUS
                plugged_in = ev_charger_connector in EV_PLUGGED_STATES or status_plugged
                self.set_charging_rule(f"⛔{self.t('ui.ready_to_charge.cable_connected_ev_not_home' if plugged_in else 'ui.ready_to_charge.ev_not_home')}")
                return None
            if ev_charger_connector not in EV_PLUGGED_STATES:
                _LOGGER.debug("Charger cable is Disconnected")
                self.set_charging_rule(f"⚠️{self.t('ui.ready_to_charge.cable_connected_not_to_ev')}")
                if not idle_off:
                    self.wake_up_ev()
                return True
            if not self.ev_power_connected():
                _LOGGER.debug("Chargeport not open")
                self.set_charging_rule(f"⚠️{self.t('ui.ready_to_charge.charge_port_closed')}")
                if not idle_off:
                    self.wake_up_ev()
                return True
            if entity_unavailable(ids["charge_port_door_entity_id"]) or entity_unavailable(ids["charge_cable_entity_id"]):
                _LOGGER.debug("Chargeport or charge cable entity not available")
                self.set_charging_rule(f"⛔{self.t('ui.ready_to_charge.ev_unavailable')}")
                if not idle_off:
                    self.wake_up_ev()
                return None
        return True

    def _minutes_since(self, moment) -> float | None:
        """Minutes from moment (naive local, like now()) to now, across a change of the clock (the time zone of the
        snapshot); None without a datetime."""
        if not isinstance(moment, datetime.datetime):
            return None
        now = self.now()
        tz = self._snap.tz if self._snap is not None else None
        if tz is None:
            return (now.replace(tzinfo=None) - moment.replace(tzinfo=None)).total_seconds() / 60
        return (now.replace(tzinfo=tz).timestamp() - moment.replace(tzinfo=tz).timestamp()) / 60

    def _charging_grace(self) -> bool:
        """Whether a charger that does not charge yet is still given time: within two cron intervals of when it was
        first seen waiting with a current to charge at (_charger_restart_waiting_since: a new plan window, a site that
        gives current again, power that stopped), of the end of the test of the charger automation, or of the last
        restart's start (the charger and the car take a while to start on the action). Not the charging session's start:
        it ends every hour. Whole minutes: the crons of one interval are not a second apart. No time to count from keeps
        the grace (no restart on missing data)."""
        grace = self.config["cron_interval"] * 2
        moments = (self._charger_restart_waiting_since, self._charger_test_released_at, self._charger_restart_started_at)
        for index, moment in enumerate(moments):
            if moment is None and index > 0:
                continue
            minutes = self._minutes_since(moment)
            if minutes is None or round(minutes) <= grace:
                return True
        return False

    def _waited_an_interval(self, moment) -> bool:
        """Whether a whole cron interval has passed since moment (not a datetime: no)."""
        minutes = self._minutes_since(moment)
        return minutes is not None and round(minutes) >= self.config["cron_interval"]

    def _charger_power_readable(self, entity_id: str) -> bool:
        """Whether the power sensor's values can be read in W now. Not when its unit is no power unit (a size is never
        guessed), nor when the sensor is unavailable and HA has dropped its unit: its last values could be kW or mW."""
        unit = self.history.units.get(entity_id)
        if not power_unit_known(unit):
            return False
        return unit is not None or self.get_state(entity_id, try_history=False, error_state=None) not in ENTITY_UNAVAILABLE_STATES

    def _charger_power_idle(self) -> bool | None:
        """Whether the charger's power shows that it does not charge, now and on average (the window of
        charging_without_rule). None when it can't be told (no power entity, unavailable, a unit that is no power): the
        status alone is no reason to stop a charger, a status that is stuck at ready while the car charges would stop it.
        The state now, not the last value before it became unavailable, and an average from the history: without one it
        can't be told."""
        entity_id = self.config["charger"]["entity_ids"]["charger_power_entity_id"]
        if not self.is_entity_configured(entity_id):
            return None
        state = self.get_state(entity_id, float_type=True, try_history=False, error_state=None)
        power = power_to_w(state, self.history.units.get(entity_id)) if state is not None and self._charger_power_readable(entity_id) else None
        if power is None:
            return None
        minutes = max(5, int(round_up(self.config["cron_interval"] / 2)))
        now = self.now()
        average = self.history.get_average_value(entity_id, now - datetime.timedelta(minutes=minutes), now, convert_to="W", error_state=None)
        if average is None:
            return None
        voltage = self.config["charger"]["power_voltage"]
        return abs(power) <= voltage and abs(float(average)) <= voltage

    def _charger_restart_reset(self, full: bool) -> None:
        """Forget the mark and when it was first seen waiting (with full the restarts made and the give-up too: it
        charged, or the cable was unplugged). Never leaves the charger disabled."""
        self.charging_is_beginning = False
        self._charger_restart_marked_at = None
        self._charger_restart_waiting_since = None
        if self.restarting_charger:
            self.restarting_charger = False
            self.start_charging(["enabled"])
        if full:
            if self.restarting_charger_count > 0 or self._charger_restart_gave_up:
                self.start_charging(["enabled"])
            self.restarting_charger_count = 0
            self._charger_restart_gave_up = False
            self._charger_restart_started_at = None
            self._charger_restart_stopped_at = None
            self._charger_restart_enabled_seen_at = None
            self._charger_restart_rule = ""

    def _charger_restart_disabling(self) -> bool:
        """With an enabled entity, from the restart's disable until the entity is seen on again and two cron intervals, at
        least 10 minutes, have passed since: some chargers report off or disconnected while disabled, and a status read
        from a cloud comes late. Not an unplug in that time. Without an enabled entity the restart is a stop at 0 A, and
        off/disconnected is an unplug."""
        enabled_entity = self.config["charger"]["entity_ids"]["enabled_entity_id"]
        if not self.is_entity_configured(enabled_entity):
            return False
        if self.restarting_charger:
            return True
        started = self._charger_restart_started_at
        if started is None or not self._charger_restart_within_an_hour():
            return False
        if self.get_state(enabled_entity, try_history=False, error_state="off") != "on":
            self._charger_restart_enabled_seen_at = None
            return self._charger_restart_within_an_hour()
        if self._charger_restart_enabled_seen_at is None:
            self._charger_restart_enabled_seen_at = self.now()
        minutes = self._minutes_since(self._charger_restart_enabled_seen_at)
        return minutes is None or round(minutes) < max(2 * self.config["cron_interval"], 10)

    def _charger_restart_within_an_hour(self) -> bool:
        """The charger is not enabled again yet after the restart: still the restart's, for at most an hour (an automation
        that never enables it again is not kept from an unplug for ever)."""
        minutes = self._minutes_since(self._charger_restart_started_at)
        return minutes is None or round(minutes) < 60

    def charger_restart_unplugged(self) -> None:
        """The cable was unplugged (charger_status_changed): the restarts made and a give-up are forgotten, also when the
        cable is in again before the next cron."""
        if not self._charger_restart_disabling():
            self._charger_restart_unplug_pending = False
            self._charger_restart_reset(full=True)

    def _charger_restart_history_emoji(self, emoji: str, replace: str | None = None) -> None:
        """Mark the session's row in the charging history. The row may be gone (an unfinished row is removed)."""
        start = self.current_charging_session["start"]
        entry = self.charging_history_db.get(start) if start else None
        if entry is None:
            return
        if replace is not None and replace in entry["emoji"]:
            entry["emoji"] = entry["emoji"].replace(replace, emoji)
        elif emoji not in entry["emoji"]:
            entry["emoji"] = f"{entry['emoji']} {emoji}".strip()
        else:
            return
        try:
            self.charging_history_combine_and_set()
        except Exception as err:  # noqa: BLE001 - the stop, the start and the notification must not be skipped for it
            _LOGGER.error("Error marking the charging history for a restart: %s %s", err, type(err))

    def is_charging(self):  # noqa: C901
        """Check that the charger charges when the plan says charge, else stop and start it (restart sequence).

        A charger that reports ready (or error) while the plan charges, after the grace (_charging_grace), with a power
        that shows it does not charge, is marked (charging_is_beginning). A whole cron interval later, still so, it is
        stopped (restarting_charger: the stop at 0 A, or the disable with an enabled entity, is what is published, see
        _charge_if_needed and ready_to_charge), and a whole cron interval after that it is enabled again and the plan
        starts it. After MAX restarts it gives up (one notification on the alarm channel), also across the session
        that ends every hour, a stop of the plan or a test of the charger automation, until it charges (status, and power
        when it can be read), is done or the cable is unplugged."""
        t = self.t
        charger = self.config["charger"]["entity_ids"]
        restarts = CHARGER_MAX_RESTARTS
        charger_status = self.get_state(charger["status_entity_id"], error_state="unavailable")
        emoji_charging_problem = f"{emoji_parse({'charging_problem': True})}"
        emoji_charging_error = f"{emoji_parse({'charging_error': True})}"

        if self._charger_restart_unplug_pending and not self._charger_restart_disabling():
            # an off/disconnected status seen while the restart had the charger disabled (charger_status_changed): still
            # so when it has settled, it was unplugged
            self._charger_restart_unplug_pending = False
            if charger_status in CHARGER_NOT_READY_STATUS:
                _LOGGER.info("Charger status is %s after the restart of the charger: unplugged", charger_status)
                self.charger_unplugged(charger_status)

        charging_by_power = self._charger_restart_gave_up and self._charger_power_idle() is False
        if charger_status in CHARGER_COMPLETED_STATUS or charger_status in CHARGER_CHARGING_STATUS or charging_by_power:
            # after giving up also the power: a status entity that only says on/connected, or hangs, would keep the
            # fail-safe charging at full power in every hour
            if charger_status in CHARGER_CHARGING_STATUS and self._charger_power_idle():
                # "charging" without power (a car that refuses it): not charging again, the restarts made are kept
                self._charger_restart_reset(full=False)
                return True
            if self.restarting_charger_count > 0 or self._charger_restart_gave_up:
                _LOGGER.info("Ev is charging as it should again")
                if self.restarting_charger_count >= 2 or self._charger_restart_gave_up:
                    self._charger_restart_history_emoji(emoji_charging_problem, replace=emoji_charging_error)
                self._charger_restart_gave_up = False  # the plan's rule is shown again
                self.my_notify(t("ui.is_charging.charging_again"), title=f"{self.title} {t('ui.is_charging.charging_title')}", always=True, persistent_notification=True)
            self._charger_restart_reset(full=True)
            return True if charger_status in CHARGER_CHARGING_STATUS else None

        if self.restarting_charger:
            # stopped for the restart: the stop is kept for a whole cron interval, so the automation acts on it. Then the
            # charger is enabled again and the plan (charge_if_needed) publishes its own action
            if not self._waited_an_interval(self._charger_restart_stopped_at):
                return None
            _LOGGER.warning("Restarting charger (attempt %s): starting it again", self.restarting_charger_count)
            self.restarting_charger = False
            self._charger_restart_started_at = self.now()
            self.start_charging(["enabled"])
            return None

        if charger_status in CHARGER_NOT_READY_STATUS and not self._charger_restart_disabling():
            # unplugged: start over (also after the plan stopped). Not a status of a charger the restart just disabled
            self._charger_restart_reset(full=True)
            return None
        if self.charger_action != "charge":
            # the plan (or the site) stopped: the restarts made and a give-up are kept for its next charge
            self._charger_restart_reset(full=False)
            return None
        if not self.ready_to_charge():
            self._charger_restart_reset(full=False)
            return None
        if not self.current_charging_session["start"] or self._charger_restart_gave_up:
            # the session ends every hour (hour_end) while the plan goes on: the mark and the restarts made are kept
            return None

        if normalize_state(charger_status) == "error":
            problem = t("ui.is_charging.charger_error")
        elif charger_status in CHARGER_READY_STATUS and charger_status not in CHARGER_HELD_STATUS and sum(self.current_charging_amps) > 0:
            problem = t("ui.is_charging.charger_restart")
        else:
            self._charger_restart_reset(full=False)  # e.g. the site gives no current: nothing to start
            return None
        if self._charger_restart_waiting_since is None:
            self._charger_restart_waiting_since = self.now()
        if self._charging_grace():
            return None
        idle = self._charger_power_idle()
        if not idle:
            if idle is None:
                _LOGGER.debug("Charger reports %s, but its power can't tell whether it charges: no restart", charger_status)
            self._charger_restart_reset(full=False)
            return None
        if not self.charging_is_beginning:
            self.charging_is_beginning = True
            self._charger_restart_marked_at = self.now()
            return None
        if not self._waited_an_interval(self._charger_restart_marked_at):
            return None

        message = f"⛔{t('ui.is_charging.charging_failed')}\n{problem}"
        self.charging_is_beginning = False
        self._charger_restart_marked_at = None
        if self.restarting_charger_count >= restarts:
            _LOGGER.warning("Charging has not started after %s restarts: giving up until it charges or is unplugged", restarts)
            # the reason, not "restarting the charger": it doesn't any more
            reason = f"{problem}\n" if normalize_state(charger_status) == "error" else ""
            # shown while the plan charges (_charge_if_needed), also in the plan's later charges
            self._charger_restart_rule = f"⛔{t('ui.is_charging.charging_failed')}\n{reason}{t('ui.is_charging.gave_up', count=restarts)}"
            self.set_charging_rule(self._charger_restart_rule)
            self._charger_restart_gave_up = True
            self._note_charger_problem("gave_up")
            self._charger_restart_history_emoji(emoji_charging_error, replace=emoji_charging_problem)
            self.my_notify(
                f"{t('ui.is_charging.ev_not_charging')}:\n{reason}{t('ui.is_charging.gave_up', count=restarts)}",
                title=f"{self.title} {t('ui.is_charging.fail_title')}",
                data={"ttl": 0, "priority": "high", "channel": "alarm_stream"}, always=True, persistent_notification=True,
            )
            return None

        self.restarting_charger = True
        self.restarting_charger_count += 1
        self._charger_restart_stopped_at = self.now()
        self._charger_restart_enabled_seen_at = None
        if self.restarting_charger_count >= 2:
            self._charger_restart_history_emoji(emoji_charging_problem)
        if self.is_entity_configured(charger["enabled_entity_id"]):
            _LOGGER.warning("Restarting charger (attempt %s): disabling the charger for now", self.restarting_charger_count)
            restarting = t("ui.is_charging.charger_restart_count", count=self.restarting_charger_count)
            self.stop_charging(["enabled"])
        else:
            _LOGGER.warning("Restarting charging (attempt %s): stopping charging for now", self.restarting_charger_count)
            restarting = t("ui.is_charging.ev_restart_count", count=self.restarting_charger_count)
            self.stop_charging()
        self._charger_restart_rule = f"{message}\n{restarting}"
        self.set_charging_rule(self._charger_restart_rule)
        self.my_notify(f"{t('ui.is_charging.ev_not_charging')}:\n{problem}\n{restarting}", title=f"{self.title} {t('ui.is_charging.fail_title')}", always=True, persistent_notification=True)
        return None

    def _note_charger_problem(self, kind: str) -> None:
        """Note a charger that did not follow the plan (JobResult.charger_problems, the repair of management/health_checks.py).

        Not while the test of the charger automation holds the charger, nor in the hour after it released it: the charger may
        still charge from the test then. Only in a job: the coordinator publishes the note."""
        if self._out is None or self._charger_hold is not None:
            return
        minutes = self._minutes_since(self._charger_test_released_at)
        if minutes is not None and round(minutes) < NOT_FOLLOWING_AFTER_TEST:
            return
        self._out.charger_problems.append(kind)

    def charging_without_rule(self) -> bool | None:
        if self._charger_restart_gave_up or self.charger_elsewhere():  # elsewhere: another car draws that power
            # the fail-safe asks for charging (_charge_if_needed): it is not charging without a rule
            self.charging_no_rule_count = 0
            self._charging_no_rule_noted = False
            return False
        minutes = max(5, int(round_up(self.config["cron_interval"] / 2)))
        now = self.now()
        past = now - datetime.timedelta(minutes=minutes)
        # just stopped (e.g. a planned hour ended): the charger may still give power until the
        # stop has reached it, and the average still holds the allowed charging (local time:
        # a stop "in the future" after the clock went back an hour doesn't count)
        if self.charger_stopped_at is not None and past < self.charger_stopped_at <= now:
            return False
        # just released from the test of the charger automation (restored, not a stop): its charging is in the average too
        released = self._minutes_since(self._charger_test_released_at)
        if released is not None and 0 <= released < minutes:
            return False
        entity_id = self.config["charger"]["entity_ids"]["charger_power_entity_id"]
        # the power in W, read in the sensor's own unit (a kW sensor reads 7.4 kW, not 7.4 W). No reading (not a power unit,
        # or unavailable without its unit) is 0 W: it never triggers, and a size is never guessed
        readable = self._charger_power_readable(entity_id)
        state = self.get_state(entity_id, float_type=True, error_state=None)
        power = abs(power_to_w(state, self.history.units.get(entity_id)) or 0.0) if readable else 0.0
        power_avg = round(abs(float(self.history.get_average_value(entity_id, past, now, convert_to="W", error_state=0.0))), 3) if readable else 0.0
        trigger_count = 3
        voltage = self.config["charger"]["power_voltage"]
        if power > voltage and power_avg > voltage:
            if self.charging_no_rule_count > 0:
                self.stop_charging(force=self.charging_no_rule_count >= 2)
            if self.charging_no_rule_count > trigger_count:
                if not self.current_charging_session["start"]:
                    self.charging_history({"Price": self.get_current_hour_price(), "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "no_rule": True}, "no_rule")
                self.set_charging_rule(f"{emoji_parse({'no_rule': True})}{self.t('ui.charging_without_rule.charging_no_rule', watt=int(power_avg))}")
                _LOGGER.warning("Charging without rule for %s power: %sW, power_avg: %sW %s times", entity_id, power, power_avg, self.charging_no_rule_count)
                if self.charging_no_rule_count == trigger_count + 1:
                    if not self._charging_no_rule_noted:  # the alarm runs on every cron of this run of it: noted once
                        self._charging_no_rule_noted = True
                        self._note_charger_problem("no_rule")
                    unavailable_entities = self.get_all_unavailable_entities()
                    if unavailable_entities:
                        lines = [f"\n\n{self.t('ui.charging_without_rule.entities_not_available')}:", *(f"\n- {entity}" for entity in unavailable_entities)]
                        self.my_notify(
                            f"{self.t('ui.charging_without_rule.check_options')}{''.join(lines)}",
                            title=f"{self.title} {self.t('ui.charging_without_rule.ev_charging_no_rule')}",
                            always=True,
                            persistent_notification=True,
                            persistent_notification_id=f"{self.name}_charging_without_rule",
                        )
                integration = self.get_integration(entity_id)
                if integration:
                    self.persistent_notification(
                        f"⛔{self.t('ui.charging_without_rule.restart_integration', entity_id=entity_id, integration=integration.capitalize())}",
                        title=f"{self.title} {self.t('ui.charging_without_rule.ev_charging_no_rule')}",
                        notification_id=f"{self.name}_charging_without_rule_{entity_id}",
                    )
                return True
            self.charging_no_rule_count += 1
        else:
            self.charging_no_rule_count = 0
            self._charging_no_rule_noted = False
        return False

    def current_hour_in_charge_hours(self):
        now = naive_timestamp(self.now())
        interval = price_interval_at(self.get_grid_prices(), now)
        if interval is None:
            return False
        candidates = [
            timestamp
            for timestamp in self.charge_hours
            if isinstance(timestamp, datetime.datetime) and interval[0] <= timestamp < interval[1]
        ]
        if not candidates:
            return False
        upcoming = [timestamp for timestamp in candidates if timestamp > now]
        return min(upcoming) if upcoming else max(candidates)

    def charge_if_needed(self, force_recalculate=False):
        """Plan and set the action entities, then publish the mode and the heartbeat.

        Attributes of sensor.<prefix>_charger_action for the user's automations:
        mode    normal / error (error: charge with max amps, like ev.py), see publish_charger_mode()
        plan_failed  whether the last plan failed, also when the mode is normal
        updated time of the last calculation; an automation can fall back to charging
                when it gets old (the integration stopped or hangs)
        """
        # before the hold: the charger test's kWh count for the kWh per charge limit too (connection_kwh.py)
        self.count_connection_kwh()
        if self.charger_hold_active():
            # the test of the automation holds the current: nothing is planned or published until it ends
            self._charger_test_publish()
            return self.charger_action
        self.charger_mode = "normal"
        self.plan_failed = False
        self.solar_phases_decided = False
        self.solar_stop_state_used = False
        self.curtail_used = False
        self.curtail_stopped = False
        self.curtail_text = ""
        try:
            self.run_step("the check for a full car before the plan", self.is_battery_fully_charged)
            self.run_step("forgetting the chosen hours that are over", self.forget_old_hour_choices)
            return self._charge_if_needed(force_recalculate)
        finally:
            if not self.solar_phases_decided or self.charger_mode == "error":
                self.end_solar_phase_wait()
            if not self.solar_stop_state_used or self.charger_mode == "error":
                self.end_solar_start_stop()
            self.run_step("the end of the solar curtailment test", self.curtailment_finish)
            self.run_step("the hours the user chose", self.publish_hour_choices)
            self.tell_site()
            self.publish_charger_mode()
            self.run_step("what the problem sensor is told", self.report_conditions)
            self.set_attr("charger_action", "updated", self.now().replace(tzinfo=self._snap.tz).isoformat() if self._snap else None)

    def _kwh_limit_stop(self) -> str:
        """The kWh per charge limit is reached: end what goes on behind the stop, and give the charging rule."""
        if self._charger_restart_gave_up:
            self._charger_restart_reset(full=True)  # it no longer asks for a charge: charging on is seen below
        if self.is_calculating_charging_loss():
            # the stop would read as a full car, and the loss would be calculated from it
            self._stop_charging_loss(self.t("ui.calculate_charging_loss.kwh_limit"))
        if self.charging_without_rule():
            return f"{self.last_charging_rule_text}\n{self.kwh_per_charge_rule()}"
        self.stop_current_charging_session()
        return self.kwh_per_charge_rule()

    def _charge_if_needed(self, force_recalculate=False):  # noqa: C901
        t = self.t
        config = self.config
        max_amps = self._max_amps
        self.rule_set_this_run = False
        # charging that no session booked (a burst at the plug-in, the tail a slow meter shows later) is booked at its own time
        # and price once the charger's power is idle; never raises
        self.book_unbooked_charging()
        try:
            charging_rule = None
            # an unplug no status event told of (unavailable between, or during a restart of Home Assistant): the manual
            # charging is off before the plan reads it
            status_entity_id = config["charger"]["entity_ids"]["status_entity_id"]
            if self.track_charger_plugged(self.get_state(status_entity_id, try_history=False, error_state=None)):
                self.preheat_unplugged()  # the car drives: the preheating ends without a stop (control/preheat.py)
            trip_date_time = self.get_trip_date_time() if self.get_trip_date_time() != reset_datetime() else reset_datetime()
            if self.is_trip_planned():
                if trip_date_time != reset_datetime() and minutes_between(self.now(), trip_date_time, error_value=0) < CHARGING_ALLOWED_AFTER_GOTO_TIME:
                    _LOGGER.info("Trip date %s exceeded by an hour. Reseting trip settings", trip_date_time)
                    self.remember_trip_away()
                    self.trip_reset()

            # ev.py ran these two as parallel tasks; the short one usually finished first
            inverter_watt, inverter_watt_solar_only = self.max_local_energy_available_remaining_period()
            self.cheap_grid_charge_hours(force_recalculate)

            inverter_amps = self.calc_charging_amps(inverter_watt, max_allowed=config["solar"]["inverter_discharging_power_limit"])[:-1]
            # a system that limits its export can cut the sun to the load: the surplus is 0 although the sun has room. With the
            # switch on, the car is let charge at the lowest step to find out (control/curtailment.py)
            try:
                inverter_amps = self.curtailment_amps(inverter_amps)
            except Exception:  # noqa: BLE001 - a test that breaks must not take the plan with it: the plain surplus decides
                _LOGGER.exception("Solar curtailment test failed, using the surplus as it is")
                self.curtailment_reset()

            powerwall_discharge_watt = 0.0
            if self.is_powerwall_configured():
                discharge_above_needed = self.get_powerwall_discharge_above_needed()
                powerwall_battery_level = self.get_powerwall_battery_level()
                powerwall_reserved_battery_level = self.get_ev_charge_after_powerwall_battery_level()
                powerwall_discharging_consumption = self.power_values(period=max(config["cron_interval"] * 2, 20))["powerwall_discharging_consumption"]
                powerwall_discharge_watt = powerwall_discharging_consumption
                if discharge_above_needed and powerwall_battery_level > powerwall_reserved_battery_level + 1.0 and powerwall_discharging_consumption < POWERWALL_DISCHARGING_TRIGGER:
                    powerwall_discharge_watt = config["solar"]["powerwall_discharging_power"]

            current_hour = self.current_hour()
            current_price = self.get_current_hour_price()
            charging_limit = min(self.range_to_battery_level(), self.get_max_recommended_charge_limit_battery_level())
            circuit_amps = inverter_amps if sum(inverter_amps) > 0.0 else max_amps()
            charger_amps = [0.0, 0.0, 0.0]
            charge_hour = self.current_hour_in_charge_hours()
            # the user's own hours (planner/hour_rules.py), the same decision as the plan's. What the user starts by hand stands
            # above them, and so does what comes before them below: the limits and the fail-safe
            by_hand = self.manual_charging_enabled() or self.manual_charging_solar_enabled() or self.is_calculating_charging_loss()
            hour_rule = None if by_hand else self.live_hour_rule(charge_hour)
            grid_blocked = hour_rule in BLOCKED
            chosen_hour = hour_rule == CHARGE and self.charging_method() != CHARGING_METHOD_OFF  # (a guest's method is that too)
            if grid_blocked or (charge_hour and hour_rule is None and self.booked_for_the_choice_only(self.charge_hours[charge_hour])):
                charge_hour = False
            if grid_blocked:
                inverter_amps = self.sun_alone_amps()
                circuit_amps = inverter_amps if sum(inverter_amps) > 0.0 else max_amps()
                powerwall_discharge_watt = 0.0
            solar_using_grid_price = False
            also_cheap_power = ""

            if sum(inverter_amps) != 0.0:
                charging_limit = self.get_max_recommended_charge_limit_battery_level()
                if self.is_solar_configured():
                    solar_using_grid_price = float(config["solar"]["production_price"]) == -1.0
                if charge_hour:
                    hour_data = self.charge_hours[charge_hour]
                    circuit_amps = max_amps()
                    charger_amps = max_amps()
                    if "half_min_avg_price" in hour_data:
                        ultra = self.get_ultra_cheap_grid_charging_max_battery_level()
                        charging_limit = charging_limit if charging_limit > ultra else ultra
                        also_cheap_power = " + Ultra cheap power"
                    elif "under_min_avg_price" in hour_data:
                        very = self.get_very_cheap_grid_charging_max_battery_level()
                        charging_limit = charging_limit if charging_limit > very else very
                        also_cheap_power = " + Cheap power"
                    else:
                        charging_limit = round_up(self.planned_hour_level(charge_hour, hour_data))
                        also_cheap_power = " + Grid Charging not enough solar production"
                    charging_limit = min(charging_limit, self.get_max_recommended_charge_limit_battery_level())

            solar = sum(inverter_amps) > 0.0 if grid_blocked else self.is_solar_production_available(inverter_watt_solar_only)
            powerwall = self.is_powerwall_discharging(powerwall_discharge_watt)
            # the fail-safe after the restarts gave up (is_charging): charge at full power whatever the plan says. A status
            # of "charging" without power counts too (else it starts and stops every cron)
            charger_status = self.get_state(config["charger"]["entity_ids"]["status_entity_id"], error_state="unavailable")
            fail_safe = self._charger_restart_gave_up and charger_status in CHARGER_READY_STATUS + CHARGER_CHARGING_STATUS + ("error",)
            # not with every charging rule off: then nothing is charged
            fail_safe = fail_safe and not self.no_charging_modes_active()

            # manual charging is turned off at the unplug, so it can be on with nothing plugged into the charger (turned on
            # before the plug-in): nothing to charge then (the charger automation would restart a charge that never
            # starts). Only the charger's own status
            # says so (also the last known one while the entity is unavailable, like everywhere else); an unknown status
            # keeps manual charging as it was, and it never asks about the own car (home or not, cable in or not), because
            # a guest's car can be on the charger
            # (not for a charger the restart disabled: it may report off or disconnected without being unplugged, and the
            # restart's own stop is published below)
            charger_unplugged = charger_status in CHARGER_NOT_READY_STATUS and not self._charger_restart_disabling()
            manual_unplugged = (self.manual_charging_enabled() or self.manual_charging_solar_enabled()) and charger_unplugged
            if charger_unplugged or (self.charging_method() != CHARGING_METHOD_ALWAYS and not chosen_hour):
                self._always_full = self._always_offered = None  # the next plug-in is looked at from the start
            if self.no_charging_modes_active() and not chosen_hour:
                if charger_unplugged and self.charging_method() == CHARGING_METHOD_OFF:
                    self.reset_unplugged_virtual_battery_level()  # (no plan asks ready_to_charge() for it with Do not charge)
                # every charging rule is off: nothing is charged, also not a solar surplus in a planned hour
                charger_amps = [0.0, 0.0, 0.0]
                if self.charging_without_rule():
                    # the car charges anyway: the alarm's rule stays, with why there is no rule for it
                    charging_rule = f"{self.last_charging_rule_text}\n⛔{t('ui.charge_if_needed.no_charging_rules')}"
                else:
                    self.stop_current_charging_session()
                    off = self.charging_method() == CHARGING_METHOD_OFF
                    charging_rule = f"⛔{t('ui.charge_if_needed.charging_off' if off else 'ui.charge_if_needed.no_charging_modes_active')}"
                    _LOGGER.debug("No charging modes active, not charging")
            elif self.kwh_per_charge_reached():
                # the user's own limit (connection_kwh.py) wins over every rule below, the fail-safe included: a plain stop until
                # the unplug. None of the rules runs, so nothing of them (a solar wait, a session, a wake-up) goes on behind it
                fail_safe = False
                charger_amps = [0.0, 0.0, 0.0]
                charging_rule = self._kwh_limit_stop()
            # the charging loss measurement charges a car that is plugged in: with the charger unplugged it falls to the
            # not-ready branch below like the plan
            elif self.is_calculating_charging_loss() and not charger_unplugged:
                limit_entity = config["ev_car"]["entity_ids"]["charging_limit_entity_id"]
                if self.is_ev_configured() and self.is_entity_configured(limit_entity):
                    completed_battery_level = float(self.get_state(limit_entity, float_type=True, error_state=100.0))
                else:
                    completed_battery_level = self.get_completed_battery_level()
                _LOGGER.info("Calculating charging loss %s%%", completed_battery_level)
                if completed_battery_level < self.get_max_recommended_charge_limit_battery_level():
                    completed_battery_level = self.get_max_recommended_charge_limit_battery_level()
                # the car must charge to the limit the measurement expects
                charging_limit = completed_battery_level
                charging_rule = f"{emoji_parse({'charging_loss': True})}{t('ui.charge_if_needed.charging_loss', percentage=completed_battery_level)}"
                circuit_amps = max_amps()
                charger_amps = max_amps()
                battery = round(completed_battery_level - self.battery_level(), 1)
                kwh = round(self.percentage_to_kwh(battery, include_charging_loss=True))
                cost = 0.0 if current_price is None else round(current_price * kwh, 2)
                self.charging_history({"Price": current_price, "Cost": cost, "kWh": kwh, "battery_level": battery, "charging_loss": True, "solar": solar, "powerwall": powerwall}, "charging_loss")
            elif (self.manual_charging_enabled() or self.manual_charging_solar_enabled()) and not manual_unplugged:
                charging_limit = self.get_max_recommended_charge_limit_battery_level()
                voltage = config["charger"]["power_voltage"]
                if not self.manual_charging_solar_enabled():
                    _LOGGER.debug("Manual charging")
                    circuit_amps = max_amps()
                    charger_amps = max_amps()
                    charging_rule = f"{emoji_parse({'manual': True})}{t('ui.charge_if_needed.manual_charging', watt=int(sum(charger_amps) * voltage))}"
                else:
                    _LOGGER.debug("Manual charging solar only")
                    charger_amps = self.calc_charging_amps(inverter_watt_solar_only, max_allowed=config["solar"]["inverter_discharging_power_limit"])[:-1]
                    # solar only: never held on grid power while the surplus is gone, but the start after it waits
                    if sum(charger_amps) > 0.0 and self.solar_start_waiting():
                        charger_amps = [0.0, 0.0, 0.0]
                        minutes = int(self.solar_phase_up_wait().total_seconds() // 60)
                        charging_rule = f"{emoji_parse({'manual': True, 'solar': True})}{t('ui.charge_if_needed.solar_waiting_to_start', minutes=minutes)}"
                    else:
                        if sum(charger_amps) <= 0.0:
                            self.solar_surplus_stop()
                        charger_amps = self.damp_solar_phases(charger_amps)
                        charging_rule = f"{emoji_parse({'manual': True, 'solar': True})}{t('ui.charge_if_needed.manual_charging_solar', watt=int(sum(charger_amps) * voltage))}"
                    circuit_amps = charger_amps
                if sum(charger_amps) > 0.0:
                    self.charging_history({"Price": self.get_solar_sell_price() if sum(inverter_amps) != 0.0 else current_price, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "manual": True, "solar": solar, **({"guest": True} if self.charger_guest() else {})}, "manual")
                else:
                    self.stop_current_charging_session()
            elif chosen_hour and not charger_unplugged and self.ready_to_charge():
                # the hour the user chose: full current like a planned hour, whatever the price, to the max recommended level (or
                # what a trip soon needs). A full car is not started over and over, as with Always charge
                charging_limit = max(self.get_max_recommended_charge_limit_battery_level(), self.always_trip_level())
                if charge_hour and not self.booked_for_the_choice_only(self.charge_hours[charge_hour]):
                    # never less than the plan has booked in it by itself (a full charge, a trip above the max level)
                    charging_limit = max(charging_limit, round_up(self.planned_hour_level(charge_hour, self.charge_hours[charge_hour])))
                charging_limit = min(charging_limit, 100.0)
                if self.always_charge_is_full(charging_limit, charger_status):
                    charger_amps = [0.0, 0.0, 0.0]
                    self.stop_current_charging_session()
                    charging_rule = f"{emoji_parse({'chosen_hour': True})}{t('ui.charge_if_needed.chosen_hour_full')}"
                else:
                    circuit_amps = max_amps()
                    charger_amps = max_amps()
                    hour_data = self.charge_hours[charge_hour] if charge_hour else {"Price": current_price, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0}
                    hour_data.update(chosen_hour=True, solar=solar, powerwall=powerwall)
                    self.charging_history(hour_data, "planned")
                    charging_rule = f"{emoji_parse({'chosen_hour': True})}{t('ui.charge_if_needed.chosen_hour', watt=int(sum(charger_amps) * config['charger']['power_voltage']))}"
            elif self.charging_method() == CHARGING_METHOD_ALWAYS and not grid_blocked and not manual_unplugged and not charger_unplugged and self.ready_to_charge():
                # Always charge: full current whenever a car is plugged in, to the max recommended level, or higher for a planned
                # trip that needs more. The load balancing still limits the current
                charging_limit = min(max(self.get_max_recommended_charge_limit_battery_level(), self.always_trip_level()), 100.0)
                if self.always_charge_is_full(charging_limit, charger_status):
                    # no current: a charger left at full current would be restarted over and over for a full car, and the load
                    # balancing would hold its current back from the other cars
                    charger_amps = [0.0, 0.0, 0.0]
                    self.stop_current_charging_session()
                    full_level = self.battery_level(unknown=None)  # the level it stopped at, which a "done" can put under the limit
                    percentage = int(charging_limit if full_level is None else min(full_level, charging_limit))
                    charging_rule = f"{emoji_parse({'always': True})}{t('ui.charge_if_needed.charging_always_full', percentage=percentage)}"
                else:
                    circuit_amps = max_amps()
                    charger_amps = max_amps()
                    charging_rule = f"{emoji_parse({'always': True})}{t('ui.charge_if_needed.charging_always', watt=int(sum(charger_amps) * config['charger']['power_voltage']))}"
                    self.charging_history({"Price": current_price, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "always": True, "solar": solar}, "always")
            elif manual_unplugged:
                # as the plan's not-ready branch below: ready_to_charge() sets the rule (cable disconnected) and does what it
                # does for an unplugged charger; the plan's rules do not take over
                self.ready_to_charge()
                # a solar surplus in a planned hour has set the amps to max above: nothing is plugged in to take them
                # (the plan's stop leaves the circuit open)
                charger_amps = [0.0, 0.0, 0.0]
                if not self.charging_without_rule():
                    self.stop_current_charging_session()
                    _LOGGER.debug("Manual charging, but the charger is unplugged")
            elif self.ready_to_charge():
                if charge_hour:
                    hour_data = self.charge_hours[charge_hour]
                    hour_data["solar"] = self.is_solar_production_available(inverter_watt_solar_only)
                    hour_data["powerwall"] = self.is_powerwall_discharging(powerwall_discharge_watt)
                    self.charging_history(hour_data, "planned")
                    battery_level_plus_charge = self.planned_hour_level(charge_hour, hour_data)
                    charging_limit = min(round_up(max(battery_level_plus_charge, self.charge_hours["max_charging_level_today"], self.range_to_battery_level())), 100.0)
                    circuit_amps = max_amps()
                    charger_amps = max_amps()
                    emoji = emoji_parse(hour_data)
                    charging_rule = t("ui.charge_if_needed.planned_charging", emoji=emoji)
                    _LOGGER.info(
                        "Charging because of %s %s%s. %sx%samps (%skWh)",
                        emoji, hour_data["Price"], t("ui.common.valuta"), int(config["charger"]["charging_phases"]), hour_data["ChargingAmps"], self.max_kwh_charging,
                    )
                elif not grid_blocked and self.switch_state("forced_charging_daily_battery_level", error_state="on") == "on" and self.battery_level() < self.get_min_daily_battery_level():
                    if current_hour in self.charge_hours["expensive_hours"]:
                        charging_rule = f"{emoji_parse({'low_battery': True})}{t('ui.charge_if_needed.low_battery_but_expensive')}"
                        _LOGGER.info("Battery under <%s%%, but power is expensive: %s", self.get_min_daily_battery_level(), date_to_string(self.charge_hours["expensive_hours"], format="%H:%M"))
                    else:
                        battery = round(self.get_min_daily_battery_level() - self.battery_level(), 1)
                        kwh = round(self.percentage_to_kwh(battery, include_charging_loss=True))
                        cost = 0.0 if current_price is None else round(current_price * kwh, 2)
                        self.charging_history({"Price": current_price, "Cost": cost, "kWh": kwh, "battery_level": battery, "low_battery": True, "solar": solar, "powerwall": powerwall}, "low_battery")
                        charging_limit = self.get_min_daily_battery_level()
                        circuit_amps = max_amps()
                        charger_amps = max_amps()
                        charging_rule = f"{emoji_parse({'low_battery': True})}{t('ui.charge_if_needed.low_battery', percentage=self.get_min_daily_battery_level())}"
                        _LOGGER.info("Charging because of under <%s%%", self.get_min_daily_battery_level())
                elif self.solar_charging_enabled() and sum(inverter_amps) != 0.0:
                    if self.battery_level() < self.get_max_recommended_charge_limit_battery_level():
                        if config["solar"]["enable_selling_during_expensive_hours"] and solar_using_grid_price and current_hour in self.charge_hours["expensive_hours"] and solar:
                            charging_rule = t("ui.charge_if_needed.solar_production_but_expensive", price=round(self.get_solar_sell_price(), 2))
                            _LOGGER.info("Ignoring solar overproduction, because of expensive hour")
                            inverter_amps = [0.0, 0.0, 0.0]
                            charger_amps = inverter_amps
                        elif self.solar_start_waiting():
                            if not self.charging_without_rule() and not fail_safe:
                                self.stop_current_charging_session()
                                minutes = int(self.solar_phase_up_wait().total_seconds() // 60)
                                charging_rule = f"{emoji_parse({'solar': True})}{t('ui.charge_if_needed.solar_waiting_to_start', minutes=minutes)}"
                        else:
                            if charge_hour:
                                hour_data = self.charge_hours[charge_hour]
                                hour_data["solar"] = solar
                                hour_data["powerwall"] = powerwall
                                self.charging_history(hour_data, "planned")
                            else:
                                self.charging_history({"Price": self.get_solar_sell_price(), "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "solar": solar, "powerwall": powerwall}, "local_energy")
                            solar_string = f"{emoji_parse({'solar': True})}{t('ui.charge_if_needed.solar')}" if solar else ""
                            powerwall_string = f"{emoji_parse({'powerwall': True})}{t('ui.charge_if_needed.powerwall')}" if powerwall else ""
                            local_energy_string = " &".join([solar_string, powerwall_string]) if solar and powerwall else solar_string or powerwall_string
                            charger_amps = circuit_amps = self.damp_solar_phases(inverter_amps)
                            charging_rule = t("ui.charge_if_needed.local_energy_charging", local_energy=local_energy_string, watt=int(sum(charger_amps) * config["charger"]["power_voltage"]))
                            if self.curtail_state in ("probing", "riding"):
                                # the amps are the curtailment test's: this rule uses them (else the test is over)
                                self.curtailment_used()
                                charging_rule = f"{emoji_parse({'solar': True})}{self.curtail_text}"
                            _LOGGER.debug("EV solar/powerwall charging at max %s%s", charger_amps, also_cheap_power)
                    else:
                        charging_rule = f"{emoji_parse({'solar': True})}{t('ui.charge_if_needed.local_energy_charging_not_needed', percentage=self.get_max_recommended_charge_limit_battery_level())}"
                        _LOGGER.debug("EV solar charging not needed, battery over %s%%", self.get_max_recommended_charge_limit_battery_level())
                else:
                    # solar charging whose surplus is gone: held for a while, or stopped (the next start then waits)
                    surplus_gone = (
                        self.solar_charging_enabled() and sum(inverter_amps) == 0.0
                        and self.battery_level() < self.get_max_recommended_charge_limit_battery_level()
                    )
                    # not after a failed curtailment test: waiting at the lowest step would buy the power it just failed on
                    # (nor in an hour without grid power)
                    held = self.solar_stop_hold() if surplus_gone and not self.curtail_stopped and not grid_blocked else None
                    if held is not None:
                        charging_limit = self.get_max_recommended_charge_limit_battery_level()
                        circuit_amps = charger_amps = held
                        # booked like solar charging: the cost is split by what was measured, so grid power costs its price
                        self.charging_history({"Price": self.get_solar_sell_price(), "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "solar": solar, "powerwall": powerwall}, "local_energy")
                        minutes = int(self.solar_phase_up_wait().total_seconds() // 60)
                        charging_rule = f"{emoji_parse({'solar': True})}{t('ui.charge_if_needed.solar_holding', minutes=minutes)}"
                        _LOGGER.debug("Too little solar surplus, waiting before the stop: %s", charger_amps)
                    else:
                        if surplus_gone and not self.curtail_stopped:
                            self.solar_surplus_stop()  # (a failed test is no stop for too little surplus: no start wait follows)
                        if not self.charging_without_rule() and not fail_safe:
                            self.stop_current_charging_session()
                            _LOGGER.debug("No rules for charging")
                            if grid_blocked:
                                charging_rule = f"🔕{t('ui.charge_if_needed.quiet_hours')}" if hour_rule == QUIET else f"🚫{t('ui.charge_if_needed.skipped_hour')}"
                            else:
                                charging_rule = self.curtail_text or t("ui.charge_if_needed.not_charging")
            else:
                # a solar surplus in a planned hour has set the amps to max above: whatever makes it not ready, nothing is
                # charged (the fail-safe below sets its own)
                charger_amps = [0.0, 0.0, 0.0]
                if not self.charging_without_rule() and not fail_safe:
                    self.stop_current_charging_session()
                    _LOGGER.debug("EV not ready to charge")

            if self.fill_up_charging_enabled() or self.smart_charging_enabled():
                charging_limit = max(charging_limit, self.get_max_recommended_charge_limit_battery_level())

            if fail_safe:
                # fail-safe: the restarts (is_charging) did not get the charger to charge on the plan. Charge at full power,
                # like an error in the plan, whatever the plan says, until it charges, is done or is unplugged (is_charging
                # ends the give-up then, and the plan decides again). The site still limits the current. Never below the
                # plan's limit (a trip may need more than the recommended level)
                charging_limit = max(charging_limit, self.get_max_recommended_charge_limit_battery_level())
                circuit_amps = max_amps()
                charger_amps = max_amps()
                self.solar_phases_decided = False  # the fail-safe's current, not the surplus's
                self.solar_stop_state_used = False
                if not self.current_charging_session["start"]:
                    self.charging_history({"Price": current_price, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "error": True}, "error")
                fail_safe = t("ui.is_charging.fail_safe_max", watt=int(sum(charger_amps) * config["charger"]["power_voltage"]))
                charging_rule = f"{self._charger_restart_rule}\n{fail_safe}" if self._charger_restart_rule else fail_safe

            if self.restarting_charger and sum(charger_amps) > 0.0:
                # the restart (is_charging) stopped or disabled the charger for this cron: starting it again here would
                # undo it in the same publish (the automation only sees the last action). The next cron starts it. A stop
                # is published like the plan's, at 0 A: a charger that is set by its current alone starts on the amps
                if self.charger_action == "stop":
                    charger_amps = [0.0, 0.0, 0.0]
                # the reason is the restart's, not the plan's charge
                charging_rule = self._charger_restart_rule or charging_rule
            elif sum(charger_amps) > 0.0:
                self.publish_charging_limit(self.verify_charge_limit(charging_limit))
                self.start_charging()
            else:
                self.stop_charging()
            if charging_rule:
                self.set_charging_rule(charging_rule)
            elif not self.rule_set_this_run:
                # no branch set a rule this run, so never keep the previous one (stale emoji)
                self.set_charging_rule(t("ui.charge_if_needed.not_charging"))
            if sum(charger_amps) <= 0.0:
                # nothing charges: the circuit stays open, or is closed when the user said the charger is alone on it
                # (_stop_circuit_amps). With a solar surplus it started at that step (e.g. 6 A), and a charger set by its
                # circuit would be held there until the next change
                circuit_amps = self._stop_circuit_amps()
            self.set_charger_phase_limits(circuit_amps, charger_amps)
            self.error_count = 0  # only errors in a row ask for a reload
            self.fail_safe_over()
        except Exception as err:  # noqa: BLE001
            # the fallback charges at the maximum (control/fail_safe.py), so the car is not left without power. Not when the kWh per
            # charge limit is known to be reached: then it stays stopped, and the mode is not "error" (the charger automation starts
            # the charger on it)
            stopped = self.fail_safe_kwh_limit_reached()
            self.plan_failed = True
            self.charger_mode = "normal" if stopped else "error"
            fallback = "the kWh per charge limit is reached, the charger stays stopped" if stopped else "charging at max, or with what the load balancing has for the car"
            error = f"{err} {type(err)}"
            message = f"Error running charge_if_needed(), {fallback}: {error}"
            _LOGGER.exception(message)
            failures = self.error_count
            if self.error_count == 3:
                reload_notice = "Reloading the integration to maybe fix error!!!"
                _LOGGER.error(reload_notice)
                self.run_step(
                    f"{FAIL_SAFE}the notification of the reload",
                    lambda: self.persistent_notification(reload_notice, title=f"{self.title} error", notification_id=f"{self.name}_charge_if_needed_restart_script"),
                )
                if self._out is not None:
                    self._out.request_reload = True
            self.error_count += 1
            if stopped:
                self.solar_phases_decided = self.solar_stop_state_used = self.curtail_used = False
                self.requested_charger_amps = [0, 0, 0]
                failed = self.fail_safe_stop()
            else:
                failed = self.fail_safe_charge()

            def notify() -> None:
                # one notification, of what the car was given
                notice = f"Error running charge_if_needed(), {fallback if stopped else self.fail_safe_text()}\nTrying to restart script to fix error in {failures}/3: {error}"
                if failed:
                    notice += f"\nAlso failed in the fail-safe, tried again at the next calculation: {', '.join(failed)}."
                self.persistent_notification(notice, title=f"{self.title} error", notification_id=f"{self.name}_charge_if_needed_restart_count_error")

            self.run_step(f"{FAIL_SAFE}the notification", notify)
        return self.charger_action
