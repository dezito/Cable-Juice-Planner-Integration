"""Triggers and reactions to state changes and settings."""
from __future__ import annotations

import asyncio
import datetime
import logging
import time
from functools import partial
from typing import Any, Callable

from homeassistant.core import Event, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.util import dt as dt_util

from ..charger_unit import charger_away, charger_guest, current_charger_id
from ..const import (
    CHARGING_LOSS_METER_TIMEOUT,
    CHARGING_METHODS,
    CONF_DEFAULT_CHARGER,
    DEFAULT_CHARGING_METHOD,
    DOMAIN,
    NUMBER_SETTINGS,
    SIGNAL_CHARGER_LINKS,
    SIGNAL_HELP_VALUES_CHANGED,
    WHAT_IF_SETTING_KEYS,
    normalize_state,
)
from ..engine.planner.hour_rules import BLOCKED, CHARGE, HOUR, rules_from
from ..utils.formatting import format_charging_rule
from ..utils.helpers import float_or_none
from .constants import (
    BATTERY_LEVEL_WAIT,
    CHARGE_TRIGGER_KEYS,
    PRICE_CHANGE_DEBOUNCE_MAX_SECONDS,
    PRICE_CHANGE_DEBOUNCE_SECONDS,
    PRICE_CHANGE_MIN_INTERVAL_SECONDS,
    PUBLIC_CHARGING_COST_DELAY,
    SETTINGS_DEBOUNCE_SECONDS,
    TRIP_CLEARED,
    TRIP_KEYS,
)

_LOGGER = logging.getLogger(__name__)


# the hours the dashboard offers to choose between
CHOOSE_HOURS_AHEAD = datetime.timedelta(hours=48)

# a tariff sensor that gave no number when the prices were read (starting up, or just updating) drops the sell prices that need it:
# they are read again at the next cron runs, this many times before the next full read at minute 2
PRICE_RETRIES_PER_HOUR = 3

# attributes Home Assistant adds itself (a restored unavailable state carries "restored"): not a change of the prices
HA_STATE_ATTRIBUTES = frozenset(
    {"restored", "friendly_name", "icon", "device_class", "state_class", "attribution", "entity_picture", "supported_features"}
)


def _lost_attributes(old_state, new_state) -> set[str]:
    """The attributes of the old state that the new one no longer has (Home Assistant's own are no price data)."""
    return (set(old_state.attributes) - set(new_state.attributes)) - HA_STATE_ATTRIBUTES


class CoordinatorEvents:
    """Triggers, charger and meter changes, settings changes and button presses."""

    leaving_charger = False  # being moved to another of its chargers: what the charger measures is no longer its
    # the guest it charged was handed to another car (charger_unit.async_hand_over_guest): what it still books of that charge
    # (the open session, the last kWh the meter shows) is the guest's, until it has let go of the charger
    guest_handed_over = False
    _price_retries = 0
    # the price trigger (_price_entity_changed, _price_step): a change not yet judged, the debounce timer and the time the first change
    # of it came, the window of the last check, the retry of an owed plan, and the owed plan itself; busy: one price job at a time
    _price_dirty = False
    _price_due = False  # the burst's maximum ran out: the check runs at the next window, even while the debounce waits
    _price_owed = False
    _price_busy = False
    _price_at_startup = False  # the check of the startup (it covers the gap before the listener): it does not hold the window
    _price_ceiling: Callable[[], None] | None = None  # the most a debounce waits after the first change of a burst
    _price_debounce: Callable[[], None] | None = None
    _price_window: Callable[[], None] | None = None
    _price_retry: Callable[[], None] | None = None

    def _register_triggers(self) -> None:
        interval = min(int(self.config["cron_interval"]), 15)
        track = partial(async_track_time_change, self.hass)
        self._unsubs.append(track(self._handle_cron, minute=f"/{interval}", second=0))
        self._unsubs.append(track(self._job_handler("hour_end", include_forecast=True), minute=59, second=0))
        self._unsubs.append(track(self._handle_price_update, minute=2, second=0))
        self._unsubs.append(track(self._job_handler("append_prices"), hour=5, minute=0, second=0))
        self._unsubs.append(track(self._economy_daily, hour=3, minute=41, second=0))
        self._unsubs.append(track(self._analysis_daily, hour=3, minute=47, second=0))
        if self.ev_configured:
            self._unsubs.append(track(self._job_handler("preheat_cron"), minute="/5", second=0))
            self._unsubs.append(track(self._charging_loss_hourly, minute=17, second=0))
            self._unsubs.append(track(self._distance_daily, hour=3, minute=53, second=0))

        charger = self.config["charger"]["entity_ids"]
        ev = self.config["ev_car"]["entity_ids"]
        listeners: dict[str, Callable] = {}
        if charger["status_entity_id"]:
            listeners[charger["status_entity_id"]] = self._charger_status_changed
        if charger["kwh_meter_entity_id"]:
            listeners.setdefault(charger["kwh_meter_entity_id"], self._kwh_meter_changed)
        if charger["cable_connected_entity_id"] and not charger["status_entity_id"]:
            listeners.setdefault(charger["cable_connected_entity_id"], self._charger_cable_changed)
        if self.ev_configured:
            port = ev["charge_port_door_entity_id"] or ev["charge_cable_entity_id"]
            if port:
                listeners.setdefault(port, self._ev_port_changed)
        if listeners:
            self._unsubs.append(async_track_state_change_event(self.hass, list(listeners), partial(self._dispatch_state_change, listeners)))
        # the price entities of the chosen providers: a change of their data plans again soon (_price_entity_changed)
        if self.price_entities:
            self._unsubs.append(async_track_state_change_event(self.hass, self.price_entities, self._price_entity_changed))
        # also a car that was moved to another charger (charger_unit.async_move_car): what is plugged in there is news
        self._was_away = self.charger_away() or self.engine.charger_was_away
        self._was_guest = self.charger_guest()
        self._unsubs.append(async_dispatcher_connect(self.hass, SIGNAL_CHARGER_LINKS, self._charger_links_changed))

    def _on_default_charger(self) -> bool:
        """The car's charging loss is that of its default charger: it is not measured on another (charger_unit.py)."""
        return current_charger_id(self.entry) == self.entry.data.get(CONF_DEFAULT_CHARGER)

    def charger_away(self) -> bool:
        """Another car, or none known, is on the charger this car shares, or the car is leaving it (charger_unit.py)."""
        return self.leaving_charger or charger_away(self.hass, self.entry)

    def charger_guest(self) -> bool:
        """This car is the one whose manual switches charge a guest's car on its charger (charger_unit.py), or was until it
        handed the guest to another car and has not yet closed what it charged."""
        if self.guest_handed_over:
            if self.engine.charger_was_away or not self.charger_away():
                self.guest_handed_over = False  # closed and booked as the guest's, or the car has the charger again
            else:
                return True
        return charger_guest(self.hass, self.entry)

    @callback
    def _charger_links_changed(self) -> None:
        """The car got or lost a shared charger: for it that is a plug-in or an unplug."""
        self._background(self._async_check_charger_commands(), "charger_commands")  # the car's chargers may have changed
        self._background(self._async_check_old_blueprint(), "old_blueprint")
        guest = self.charger_guest()
        if guest != self._was_guest:
            self._was_guest = guest
            self._background(self.async_run_job("recalculate", include_forecast=True), "charger_guest")
        away = self.charger_away()
        if away == self._was_away:
            return
        self._was_away = away
        status_id = self.config["charger"]["entity_ids"]["status_entity_id"]
        if status_id and (state := self.hass.states.get(status_id)) is not None:
            new, old = ("disconnected", state.state) if away else (state.state, "disconnected")
            self._async_status_seen(new, old)
        self._background(self.async_run_job("recalculate", include_forecast=True), "charger_role")

    def _job_handler(self, job_name: str, **kwargs) -> Callable:
        @callback
        def _handler(_now: datetime.datetime) -> None:
            self._background(self.async_run_job(job_name, **kwargs), job_name)

        return _handler

    @callback
    def _handle_price_update(self, _now: datetime.datetime) -> None:
        self._price_retries = 0
        self._price_covered()  # the read starts now: the states it reads cover a change before it
        self._background(self._async_scheduled_price_read(), "price_update")

    @callback
    def _price_entity_changed(self, event: Event) -> None:
        """A price entity's data changed. Its attributes hold the rows, so a state that ticks over with the same attributes (the
        current price of the hour) is no change. An attribute that disappeared (a tariff or a fee, say) is no change to judge here,
        unless the sensor came back from unavailable (Home Assistant restores its attributes then, see _lost_attributes). The change is
        debounced (PRICE_CHANGE_DEBOUNCE_SECONDS, at most PRICE_CHANGE_DEBOUNCE_MAX_SECONDS after the first one); then _price_step
        checks it (the engine's price_trial)."""
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        if new_state is None or (old_state is not None and old_state.attributes == new_state.attributes):
            return
        if old_state is not None and old_state.state not in ("unavailable", "unknown") and _lost_attributes(old_state, new_state):
            _LOGGER.debug("A price entity lost an attribute: its prices are not checked on this change")
            return
        if self._price_ceiling is None:  # armed by the first change not yet checked: a burst is checked this long after it began
            self._price_ceiling = async_call_later(self.hass, PRICE_CHANGE_DEBOUNCE_MAX_SECONDS, self._price_ceiling_ended)
        self._price_dirty = True
        if self._price_debounce is not None:
            self._price_debounce()
        self._price_debounce = async_call_later(self.hass, PRICE_CHANGE_DEBOUNCE_SECONDS, self._price_debounce_ended)

    @callback
    def _price_ceiling_ended(self, _now: datetime.datetime) -> None:
        """A burst of changes that never lets the debounce end: the check is due (it runs when the window allows, with the last state)."""
        self._price_ceiling = None
        self._price_due = True
        if self._price_debounce is not None:
            self._price_debounce()
            self._price_debounce = None
        self._price_step()

    def _price_covered(self) -> None:
        """A read that starts now has the states as they are: the change is covered, no check of it is needed."""
        self._price_dirty = False
        self._price_due = False
        if self._price_ceiling is not None:
            self._price_ceiling()
            self._price_ceiling = None

    @callback
    def _price_debounce_ended(self, _now: datetime.datetime) -> None:
        self._price_debounce = None
        self._price_step()

    @callback
    def _price_window_ended(self, _now: datetime.datetime) -> None:
        self._price_window = None
        self._price_step()

    @callback
    def _price_retry_ended(self, _now: datetime.datetime) -> None:
        self._price_retry = None
        self._price_step()

    @callback
    def _price_step(self) -> None:
        """The one place that starts price work, one job at a time. An owed plan runs first and is never held back by the window
        (the plan after a failure waits PRICE_CHANGE_MIN_INTERVAL_SECONDS). A change is checked once the debounce is over and the
        window of the last check is over: at most one check per PRICE_CHANGE_MIN_INTERVAL_SECONDS caused by the trigger."""
        if not self.started or self._unloaded or self._price_busy or self.price_provider is None:
            return
        if self._price_owed and self._price_retry is None:
            self._price_busy = True
            self._background(self._async_price_plan(), "price_replan")
            return
        if self._price_dirty and self._price_window is None and (self._price_debounce is None or self._price_due):
            self._price_covered()
            if not self._price_at_startup:
                self._price_window = async_call_later(self.hass, PRICE_CHANGE_MIN_INTERVAL_SECONDS, self._price_window_ended)
            self._price_at_startup = False
            self._price_busy = True
            self._background(self._async_price_check(), "price_check")

    async def _async_price_check(self) -> None:
        """The engine's price_trial: judged before anything is stored; stored (and planned) only when the prices changed and no hour
        was lost. A change that is stored makes the plan owed."""
        try:
            result = await self.async_run_job("price_trial", include_prices=True, price_trial=True)
            if result.error is None and result.value == "changed":
                self._price_owed = True
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - the change is not forgotten: it is checked again when the next window opens
            if self._unloaded:
                _LOGGER.debug("The price check stopped by the unload: %s", err)
            else:
                self._price_dirty = True
                self._price_due = True
                _LOGGER.warning("The price check failed, it is tried again in the next window: %s %s", err, type(err))
        finally:
            self._price_busy = False
            self._price_step()

    async def _async_price_plan(self) -> None:
        """The plan for the price change: the same job as a cron run (charge_trigger plans only when the plan's inputs changed). A plan
        that failed (an error in its result, or an exception) stays owed and is tried again after the retry interval."""
        ok = False
        try:
            result = await self.async_run_job("charge_trigger", include_forecast=True)
            ok = result.error is None and result.value is not False  # False: the plan failed inside (charge_trigger's answer)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - the plan raised instead of returning: it is owed all the same
            if self._unloaded:
                _LOGGER.debug("The price plan stopped by the unload: %s", err)
            else:
                _LOGGER.exception("The plan for a price change failed")
        finally:
            self._price_busy = False
        if ok:
            self._price_owed = False
        elif self.started and not self._unloaded:
            self._price_retry = async_call_later(self.hass, PRICE_CHANGE_MIN_INTERVAL_SECONDS, self._price_retry_ended)
        self._price_step()

    async def _async_scheduled_price_read(self) -> None:
        """The scheduled read (minute 2, the tariff retries). It reads the states of its own moment, so a change before it is covered
        (the debounced check then has nothing to do). The job says whether the stored prices changed (in its own thread, under the
        job lock); if they did, the plan is owed once (the cron would plan later)."""
        result = await self.async_run_job("price_update", include_prices=True, compare_prices=True)
        if result.value is not False:  # False only when the stored prices were the same before and after the read
            self._price_owed = True
            self._price_step()

    @callback
    def _handle_cron(self, _now: datetime.datetime) -> None:
        self._read_prices_again_when_a_tariff_is_unknown()
        self._background(self.async_run_job("cron", include_forecast=True), "cron")

    def _read_prices_again_when_a_tariff_is_unknown(self) -> None:
        """Without this the sell prices stay dropped until minute 2 of the next hour. A tariff sensor that stays unknown (disabled,
        gone) is read this few times an hour: the repair names it."""
        if self._price_retries >= PRICE_RETRIES_PER_HOUR:
            return
        try:
            provider = self.price_provider
            unknown = provider is not None and provider.has_unknown_tariff(self.hass.states.get) is True
        except Exception:  # noqa: BLE001
            return
        if unknown:
            self._price_retries += 1
            self._price_covered()
            self._background(self._async_scheduled_price_read(), "price_update")

    @callback
    def _dispatch_state_change(self, listeners: dict[str, Callable], event: Event) -> None:
        new_state = event.data.get("new_state")
        old_state = event.data.get("old_state")
        new = new_state.state if new_state else None
        old = old_state.state if old_state else None
        if new == old:
            return  # PyScript state triggers only fire when the state changes
        listeners[event.data["entity_id"]](new, old)

    @callback
    def _charger_status_changed(self, value, old_value) -> None:
        if self.charger_away():
            return  # another car's plug-in and charging
        self._async_status_seen(value, old_value)

    @callback
    def _async_status_seen(self, value, old_value) -> None:
        """A change of the charger status as this car sees it."""
        # a state the charger blueprint gave as charging or done is the built in one (coordinator/status_states.py)
        value, old_value = self.canonical_status(value), self.canonical_status(old_value)
        if normalize_state(value) == normalize_state(old_value):
            return  # e.g. Charging -> charging, or two states the blueprint gives as done: nothing happened
        if self.settings.get("calculate_charging_loss") and self._on_default_charger():
            self._background(self._async_charging_loss("status", value, old_value), "charging_loss")
        self._background(self._async_charger_status_flow(value, old_value), "charger_status")

    async def _async_charger_status_flow(self, value, old_value) -> None:
        result = await self.async_run_job("charger_status_changed", value, old_value)
        if result.value != "wait":
            return
        if not self.ev_configured:
            # wait_until_battery_level_input: the user enters the battery level of the car
            deadline = time.monotonic() + BATTERY_LEVEL_WAIT.total_seconds()
            while time.monotonic() < deadline and int(float_or_none(self.settings.get("battery_level")) or 0) <= 0:
                await asyncio.sleep(5)
            _LOGGER.info("Battery level input: %s", self.settings.get("battery_level"))
            if int(float_or_none(self.settings.get("battery_level")) or 0) <= 0:
                _LOGGER.info("Battery level was not entered within %s; skipping plug-in processing", BATTERY_LEVEL_WAIT)
                return
        await self.async_run_job("charger_connected", value, include_forecast=True)

    @callback
    def _kwh_meter_changed(self, value, old_value) -> None:
        if self.settings.get("calculate_charging_loss") and not self.charger_away() and self._on_default_charger():
            self._background(self._async_charging_loss("kwh_meter", value, old_value), "charging_loss")

    async def _async_charging_loss(self, source: str, value=None, old_value=None) -> None:
        """Charging loss measurement. After charging completed the engine waits for the
        kWh meter; a slow meter that never updates is read once CHARGING_LOSS_METER_TIMEOUT
        later."""
        result = await self.async_run_job("calculate_charging_loss", source, value, old_value)
        if self._unloaded:
            return  # the unload has stopped the timers already
        if result.value == "wait_for_meter":
            self._cancel_charging_loss_timeout()
            self._charging_loss_timeout = async_call_later(self.hass, CHARGING_LOSS_METER_TIMEOUT, self._charging_loss_timed_out)
        elif not self.settings.get("calculate_charging_loss"):
            self._cancel_charging_loss_timeout()

    @callback
    def _charging_loss_timed_out(self, _now) -> None:
        self._charging_loss_timeout = None
        if self.settings.get("calculate_charging_loss"):
            self._background(self._async_charging_loss("timeout"), "charging_loss")

    @callback
    def _cancel_charging_loss_timeout(self) -> None:
        if self._charging_loss_timeout:
            self._charging_loss_timeout()
            self._charging_loss_timeout = None

    @callback
    def _charger_cable_changed(self, value, old_value) -> None:
        if not self.charger_away():
            self._background(self.async_run_job("charger_cable_changed", value, old_value), "charger_cable")

    @callback
    def _ev_port_changed(self, value, old_value) -> None:
        self._background(self.async_run_job("ev_port_changed", value, old_value), "ev_port")

    @callback
    def async_store_trip_fields(self, fields: dict[str, Any], *, reset: bool = False) -> None:
        """The AI control tool's trip change, stored at once: the trip's fields together (or the four cleared), and on a clear the
        trip's preheat off, as the trip_reset button does. The entities are told. Nothing is planned here: async_trip_flow does that.
        Stored before the job runs, so a value the user sets while the job waits is not overwritten by it."""
        if not self.started or self._unloaded:
            raise RuntimeError("Cable Juice Planner is not running")
        if not reset and set(fields) != set(TRIP_KEYS):
            raise ValueError("a trip is set with all of its four fields")
        values = dict(TRIP_CLEARED) if reset else {key: fields[key] for key in TRIP_KEYS}
        if reset and self.settings.get("trip_preheat"):
            values["trip_preheat"] = False
        for key, value in values.items():
            self.settings[key] = value
        for key in values:
            async_dispatcher_send(self.hass, self.signal, key)

    async def async_trip_flow(self, reset: bool, before: dict[str, Any]) -> bool:
        """What the dashboard does after a trip change: the job for the trip (its trip days, the remembered trip), then the plan is
        calculated again, as after any settings change. Awaited by the AI control tool, so its answer comes after the plan.
        Returns False when one of the two jobs failed, so the answer can say so."""
        trips = await self.async_run_job("trips_set_together", reset, before)
        plan = await self.async_run_job("recalculate", include_forecast=True)
        return trips.error is None and plan.error is None

    async def async_choose_hours(self, start: datetime.datetime | None, hours: int, choice: str) -> dict[str, Any]:
        """Charge in, or leave out, hours the user chose (the action choose_hours and the dashboard's buttons; engine/control/
        hour_choices.py), and plan again at once. Returns the hours that are chosen now, with what the plan makes of them."""
        if not self.started or self._unloaded:  # the stored choices are not read yet
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="history_not_ready", translation_placeholders={"title": self.title})
        answer = await self.async_run_job("choose_hours", start, hours, choice)
        if answer.error is not None:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="action_failed", translation_placeholders={"error": str(answer.error)})
        if answer.value is not None:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key=answer.value)
        asked = dt_util.utcnow()
        plan = await self.async_run_job("recalculate", include_forecast=True)
        built = getattr(self.engine, "plan_built_at", None)  # (None until the first plan)
        if self.engine._charger_hold is not None:
            failed = False  # a test of the charger's automation: the plan is made when it ends
        elif plan.error is not None and (built is None or built < asked):
            failed = True  # (a step that failed after the plan is in the log)
        else:
            failed = (self.attributes.get("charger_action") or {}).get("plan_failed") is True
        if failed:
            # the choice is kept; until a plan works the fail-safe charges, also in an hour left out
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="hours_plan_failed")
        return {"choices": list((self.attributes.get("chosen_hour") or {}).get("choices") or [])}

    def grid_charging_blocked(self, moment: datetime.datetime) -> bool:
        """Whether the user's hours keep this aware moment free of charging from the grid: for what charges without the engine (the
        trial charge of charger_unit.py), by the same rules as the plan."""
        return rules_from(self.settings.get, dt_util.get_default_time_zone(), moment, self.engine.hour_choices).at(moment) in BLOCKED

    # what the dashboard's select entities say the button apply_chosen_hour is about (kept in memory only)
    chosen_hour_start: datetime.datetime | None = None
    chosen_hour_action = CHARGE

    def hour_options(self) -> dict[str, datetime.datetime]:
        """{label in local time: hour in UTC} of the hours of the plan that can be chosen, two days ahead. The second of the repeated
        hours in the autumn has its own label."""
        now, options = dt_util.utcnow(), {}
        for hour in sorted(hour for hour in self.engine.known_hours if now < hour + HOUR and hour < now + CHOOSE_HOURS_AHEAD):
            label = dt_util.as_local(hour).strftime("%d/%m %H:%M")
            options[f"{label} (2)" if label in options else label] = hour
        return options

    def chosen_hour(self) -> datetime.datetime | None:
        """The hour picked in the select chosen_hour; None when none is, or when it is over (never another hour instead)."""
        return self.chosen_hour_start if self.chosen_hour_start in self.hour_options().values() else None

    @callback
    def async_set_setting(self, key: str, value: Any, source: str = "user") -> None:
        """A setting entity changed. source: initial, user (entity) or engine (job result)."""
        old = self.settings.get(key)
        self.settings[key] = value
        if old != value and key in NUMBER_SETTINGS:
            self.hass.loop.call_soon(
                async_dispatcher_send, self.hass, self.signal, SIGNAL_HELP_VALUES_CHANGED
            )
        if source == "initial" or old == value or not self.started:
            return
        if source == "engine":
            async_dispatcher_send(self.hass, self.signal, key)
        _LOGGER.debug("Setting %s changed from %s to %s (%s)", key, old, value, source)
        triggered_charge = self._setting_trigger(key, value, old)
        if source == "user" and not triggered_charge and key not in WHAT_IF_SETTING_KEYS:
            if self._settings_debounce:
                self._settings_debounce()
            self._settings_debounce = async_call_later(self.hass, SETTINGS_DEBOUNCE_SECONDS, self._settings_changed)

    @callback
    def async_initial_charging_method(self, restored: str | None) -> None:
        """The charging method at start: the one the select restored (see select.py), else the default."""
        self.async_set_setting("charging_method", restored if restored in CHARGING_METHODS else DEFAULT_CHARGING_METHOD, source="initial")

    def _setting_trigger(self, key: str, value: Any, old: Any) -> bool:
        """Run the PyScript state trigger of a setting. True if it already planned."""
        if key in CHARGE_TRIGGER_KEYS:
            if key == "calculate_charging_loss":
                if value and not self._on_default_charger():
                    self._background(self.async_run_job("refuse_charging_loss"), "charging_loss")
                else:
                    self._background(self._async_charging_loss("switch", value), "charging_loss")
            self._background(self.async_run_job("charge_trigger", key, include_forecast=True), "charge_trigger")
            return True
        if key in TRIP_KEYS:
            self._background(self.async_run_job("trips_changed", key, value), "trips")
            return False
        if key == "public_charging_session_cost":
            self._background(self._async_public_cost_flow(value), "public_cost")
            return True
        return False

    @callback
    def _settings_changed(self, _now) -> None:
        self._settings_debounce = None
        self._background(self.async_run_job("recalculate", include_forecast=True), "recalculate")

    @callback
    def async_press(self, key: str) -> None:
        if not self.started:
            return
        if key == "enforce_planning":
            self._background(self.async_run_job("charge_trigger", key, include_forecast=True), "enforce_planning")
        elif key == "trip_reset":
            self._background(self.async_run_job("trips_changed", key, None), "trip_reset")
        elif key == "recalculate_charging_loss":
            self._background(self.async_recalculate_charging_loss(), "charging_loss_recalculate")
        elif key == "reset_charging_curve":
            self._background(self._async_reset_charging_curve(), "charging_curve_reset")
        elif key == "run_what_if":
            self._background(self.async_run_what_if(), "what_if")
        elif key == "run_what_if_settings":
            self._background(self.async_run_what_if_settings(), "what_if_settings")
        elif key == "run_what_if_no_solar":
            self._background(self.async_run_what_if_no_solar(), "what_if_no_solar")

    async def _async_reset_charging_curve(self) -> None:
        await self.async_run_job("reset_virtual_charging_curve")
        # the plan no longer counts on the forgotten limits
        await self.async_run_job("charge_trigger", "enforce_planning", include_forecast=True)

    async def _async_public_cost_flow(self, value) -> None:
        result = await self.async_run_job("public_charging_cost_changed", float_or_none(value))
        if result.value != "add":
            return
        if self._public_cost_task and not self._public_cost_task.done() and self._public_cost_task is not asyncio.current_task():
            self._public_cost_task.cancel()
        self._public_cost_task = asyncio.current_task()
        await asyncio.sleep(PUBLIC_CHARGING_COST_DELAY)
        await self.async_run_job("add_public_charging_session")

    @callback
    def set_charging_rule(self, text: str) -> None:
        """Progress text during startup (the engine sets the rule afterwards)."""
        self.data["current_charging_rule"] = format_charging_rule(text)
        async_dispatcher_send(self.hass, self.signal, "current_charging_rule")
