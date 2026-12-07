"""Preheating the car before the next departure.

The preheating CJP started is remembered (runtime state) and published on the charger action for the charger blueprint:
``preheat`` is ``on`` (started), ``stop`` (CJP asks for the stop: the car did not leave) or ``off`` (none, or the car was
unplugged or is away from home: it drives, so nothing is stopped). One start per departure, also after a restart and for a car whose climate the
user turned off. A preheating whose stop was never seen is forgotten (as off, without a stop) once its stop window has passed
and the day of its departure is over, so it never blocks another day.

``preheat_info`` is this preheating. ``preheating`` is the flag of the drive statistics (history/efficiency.py): saved at the
start of a preheating, so the unplug that follows does not save them again. Only drive_efficiency (and the restart) set it.
"""
from __future__ import annotations

import datetime
import logging

from ...const import ENTITY_UNAVAILABLE_STATES, EV_PLUGGED_STATES
from ...utils.helpers import day_of_week_text, minutes_between, reset_datetime

_LOGGER = logging.getLogger(__name__)

BUTTON_DOMAINS = ("button", "input_button")
SWITCH_DOMAINS = ("switch", "input_boolean")
# the stop when the car did not leave: more than STOP_LEAD_FACTOR x the lead time after the departure, for STOP_WINDOW_MINUTES
STOP_LEAD_FACTOR = 3
STOP_WINDOW_MINUTES = 10


def preheat_lead_time(minutes: float, thawing: bool) -> float:
    """Double the configured preheat lead time when frost requires defrosting."""
    return minutes * 2 if thawing else minutes


def preheat_stop_window(minutes_before: float) -> tuple[float, float]:
    """The stop of a car that did not leave, in minutes after the departure: after the first, up to and with the second.

    Judged on the configured lead time, not the doubled one of frost."""
    first = minutes_before * STOP_LEAD_FACTOR
    return first, first + STOP_WINDOW_MINUTES


class ControlPreheat:
    """Preheating the car before the next departure."""

    # ------------------------------------------------------------------ #
    # The remembered preheating (runtime state) and its attributes
    # ------------------------------------------------------------------ #

    def _preheat_iso(self, moment: datetime.datetime | None) -> str | None:
        if not isinstance(moment, datetime.datetime):
            return None
        return moment.replace(tzinfo=self._snap.tz).isoformat() if self._snap else moment.isoformat()

    def publish_preheat(self) -> None:
        """The preheating on the charger action (the charger blueprint), also off: the blueprint starts only on a change from off."""
        if not self.is_ev_configured():
            return
        info = self.preheat_info or {}
        self.set_attr("charger_action", "preheat", info.get("state", "off"))
        self.set_attr("charger_action", "preheat_departure", self._preheat_iso(info.get("departure")))
        self.set_attr("charger_action", "preheat_started_at", self._preheat_iso(info.get("started_at")))
        self.set_attr("charger_action", "preheat_until", self._preheat_iso(info.get("until")))
        self.set_attr("charger_action", "preheat_defrost", bool(info.get("defrost", False)))

    def preheat_running(self) -> bool:
        """A preheating CJP started that has not been stopped or ended."""
        return self.preheat_info is not None and self.preheat_info["state"] == "on"

    def _set_preheat(self, info: dict | None) -> None:
        self.preheat_info = info
        self.mark_dirty("runtime")
        self.publish_preheat()

    def restore_preheat(self, saved) -> None:
        """The remembered preheating from the runtime state (startup); anything unreadable is no preheating."""
        info = None
        if (
            isinstance(saved, dict)
            and saved.get("state") in ("on", "stop")
            and all(isinstance(saved.get(key), datetime.datetime) for key in ("departure", "until"))
            and (saved.get("started_at") is None or isinstance(saved["started_at"], datetime.datetime))
        ):
            info = {key: saved.get(key) for key in ("state", "departure", "started_at", "until")}
            info["defrost"] = saved.get("defrost") is True
        self.preheat_info = info
        # the drive statistics were saved at its start: the unplug that follows must not save them again
        self.preheating = self.preheat_running()
        self.expire_preheat()
        self.publish_preheat()

    def expire_preheat(self) -> None:
        """Forget a preheating whose stop window has passed on an earlier day than today (no stop is sent)."""
        info = self.preheat_info
        now = self.now()
        if info is not None and now > info["until"] and now.date() > info["departure"].date():
            _LOGGER.info("Forgetting the preheating for %s: its stop was not seen", info["departure"])
            self._set_preheat(None)
            # its unplug was not seen either: the next unplug saves the drive statistics again
            self.preheating = False

    def preheat_unplugged(self) -> None:
        """The car was unplugged: it drives, the preheating ends without a stop (the flag of the drive statistics is theirs)."""
        if self.preheat_info is not None:
            self._set_preheat(None)

    def _ev_surely_away(self) -> bool:
        """Away from home, read now, and nothing shows the car plugged in: a location (or, without one, a charger status or
        cable) that is unavailable is no proof, and a wrong away (GPS drift) of a car still plugged in is none either. An off
        here leaves its climate running, so a doubt keeps the preheating and its stop."""
        ids = self.config["ev_car"]["entity_ids"]
        if self.charger_plugged is True:
            return False
        for entity_id in (ids["charge_port_door_entity_id"], ids["charge_cable_entity_id"]):
            if self.is_entity_configured(entity_id) and self.get_state(entity_id, try_history=False, error_state=None) in EV_PLUGGED_STATES:
                return False
        if self.is_ev_home():
            return False
        sources = [ids["location_entity_id"]] if self.is_entity_configured(ids["location_entity_id"]) else [
            entity_id
            for entity_id in (self.config["charger"]["entity_ids"]["status_entity_id"], self.config["charger"]["entity_ids"]["cable_connected_entity_id"])
            if self.is_entity_configured(entity_id)
        ]
        return all(self.get_state(entity_id, try_history=False, error_state=None) not in ENTITY_UNAVAILABLE_STATES for entity_id in sources)

    def _preheat_started_for(self, departure: datetime.datetime) -> bool:
        return self.preheat_running() and self.preheat_info["departure"] == departure

    def preheat_ev(self) -> None:  # noqa: C901
        t = self.t

        def stop_preheat_no_driving(next_drive, now, preheat_min_before):
            first, last = preheat_stop_window(preheat_min_before)
            return minutes_between(next_drive, now, error_value=first + 1) > first and minutes_between(next_drive, now, error_value=last + 1) <= last

        # before the checks below: a preheating that is over must not be kept by a switch that is off or a car that is away
        self.expire_preheat()
        if not self.is_ev_configured():
            return
        if self.preheat_running() and self._ev_surely_away():
            # it drives (a car without a charger status, port or cable has no unplug): ended without a stop
            self.preheat_unplugged()
        if not self.workplan_charging_enabled() or self.charger_guest():  # a guest's car is not preheated
            return
        climate_entity = self.config["ev_car"]["entity_ids"]["climate_entity_id"]
        if not self.is_entity_available(climate_entity):
            return
        if not self.ready_to_charge():
            return
        preheat_min_before = self.number_state("preheat_minutes_before")
        if preheat_min_before is None or preheat_min_before <= 0.0:
            return

        preheat = False
        now = self.now()
        trip_date_time = self.get_trip_date_time()
        next_work_time = reset_datetime()
        learned_departure = None
        try:
            day_name = day_of_week_text(now)
            # the departure the plan uses: the entered one, and with Learn departure and homecoming on the earlier of the entered and the
            # learned (today, while the car is still plugged in after the learned departure, the entered one again)
            work_time = self.effective_workday_times(day_name, now.date())[0]
            learned_departure = self.learned_departure_in_use(day_name)
            if self.switch_state(f"workday_{day_name}") == "on" and work_time is not None:
                next_work_time = now.replace(hour=work_time.hour, minute=work_time.minute, second=0, microsecond=0)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error(err)
        next_work_time_diff = abs(now - next_work_time)
        trip_date_time_diff = abs(now - trip_date_time)
        next_drive = next_work_time if min(next_work_time_diff, trip_date_time_diff) == next_work_time_diff else trip_date_time
        is_trip = next_drive == trip_date_time
        # The stop (the car did not move) is judged against the departure the plan uses, and also against the learned one the
        # preheating was started for: the plan moves to the entered departure when the car did not leave at the learned one. After a
        # restart that is not remembered, then today's learned departure stands in for it (never on a trip day). With learning off,
        # fewer than 3 days, a night shift or a trip nothing is added: it is the departure alone, as it was.
        stop_candidates = [next_drive]
        # the departure the running preheating was started for (remembered over a restart)
        if self.preheat_running() and self.preheat_info["departure"] not in stop_candidates:
            stop_candidates.append(self.preheat_info["departure"])
        if self._preheat_departure is not None:
            stop_candidates.append(self._preheat_departure)
        elif learned_departure is not None and not is_trip:
            stop_candidates.append(now.replace(hour=learned_departure.hour, minute=learned_departure.minute, second=0, microsecond=0))
        cancel_for = next((candidate for candidate in stop_candidates if stop_preheat_no_driving(candidate, now, preheat_min_before)), None)

        outdoor_temp = 0.0
        forecast_temp = 0.0
        heating_type = t("ui.preheat_ev.preheating")
        forecast_ids = self.config["forecast"]["entity_ids"]
        try:
            if forecast_ids["outdoor_temp_entity_id"]:
                value = self.get_state(forecast_ids["outdoor_temp_entity_id"], float_type=True, error_state=None)
                if value is None:
                    # unavailable and no value the last day: the forecast temperature decides
                    _LOGGER.debug("Outdoor temperature %s not available, using the forecast", forecast_ids["outdoor_temp_entity_id"])
                else:
                    outdoor_temp = float(value)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Cant get outdoor temp from entity %s: %s", forecast_ids["outdoor_temp_entity_id"], err)
        try:
            try:
                forecast_temp = float(self.get_attr(forecast_ids["hourly_service_entity_id"], "temperature"))
            except Exception:  # noqa: BLE001
                forecast_temp = float(self.get_attr(forecast_ids["daily_service_entity_id"], "temperature"))
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Cant get forecast temp: %s", err)
        thawing = outdoor_temp <= -1.0 or forecast_temp <= -1.0

        preheat_lead = preheat_lead_time(preheat_min_before, thawing)
        if 0 < minutes_between(now, next_drive, error_value=-1) <= preheat_lead:
            if next_drive == trip_date_time:
                preheat = self.switch_state("trip_preheat") == "on"
            else:
                preheat = self.switch_state(f"preheat_{day_of_week_text(next_drive)}") == "on"

        climate_state = self.get_state(climate_entity, error_state="unknown")
        integration = self.get_integration(climate_entity)
        domain = climate_entity.split(".")[0]
        notify_type = None

        if integration in ("tessie", "cupra_we_connect"):
            # the climate state tells if the car is heating (like the services ev.py called)
            heating_state = "heating" if integration == "cupra_we_connect" else "heat_cool"
            # once per departure: a climate the user turned off is not turned on again
            if preheat and climate_state == "off" and not self._preheat_started_for(next_drive):
                notify_type = "preheat_start"
            elif climate_state == heating_state and cancel_for is not None:
                notify_type = "preheat_cancel"
            elif climate_state != heating_state:
                self._preheat_departure = None
        elif domain in BUTTON_DOMAINS + SWITCH_DOMAINS or domain == "climate":
            # other cars: the running preheating decides (ev.py pressed a button or toggled a switch)
            if self.preheat_running():
                if cancel_for is not None:
                    notify_type = "preheat_cancel"
            elif preheat:
                notify_type = "preheat_start"
            else:
                self._preheat_departure = None
        else:
            _LOGGER.warning("Integration %s not supported", integration)
            return

        if notify_type == "preheat_start":
            if thawing:
                heating_type = t("ui.preheat_ev.thawing")
            _LOGGER.info("Preheating ev car (%s)", heating_type)
            # only a preheating for the learned departure is remembered (the plan's departure can move away from it)
            self._preheat_departure = next_drive if learned_departure is not None and not is_trip and next_drive.time() == learned_departure else None
            until = next_drive + datetime.timedelta(minutes=preheat_stop_window(preheat_min_before)[1])
            self._set_preheat({"state": "on", "departure": next_drive, "started_at": now, "until": until, "defrost": thawing})
            self.fire_ev_request(
                "preheat_start",
                departure=next_drive.strftime("%H:%M"),
                defrost=thawing,
                departure_at=self._preheat_iso(next_drive),
                until=self._preheat_iso(until),
            )
            self.drive_efficiency("preheat_start")
        elif notify_type == "preheat_cancel":
            _LOGGER.info("Car not moved stopping preheating ev car")
            departure = cancel_for or next_drive
            started = self.preheat_info or {}
            # until is now the time of the stop (the blueprint stops a lost stop for a while after it)
            self._set_preheat(
                {"state": "stop", "departure": departure, "started_at": started.get("started_at"), "until": now, "defrost": bool(started.get("defrost"))}
            )
            self.fire_ev_request("preheat_stop", departure=departure.strftime("%H:%M"), departure_at=self._preheat_iso(departure))
            self._preheat_departure = None
            self.drive_efficiency("preheat_cancel")

        if self.config["notification"]["preheating"]:
            if notify_type == "preheat_start":
                self.my_notify(t("ui.preheat_ev.preheat_start", heating_type=heating_type, time=next_drive.strftime("%H:%M")), title=self.title)
            elif notify_type == "preheat_cancel":
                self.my_notify(t("ui.preheat_ev.preheat_cancel", time=(cancel_for or next_drive).strftime("%H:%M")), title=self.title)

    def preheat_cron(self) -> None:
        self.preheat_ev()
