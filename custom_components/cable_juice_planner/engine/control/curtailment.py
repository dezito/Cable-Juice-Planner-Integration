"""Solar curtailment probing: charging on sun that the inverter holds back.

A system that limits its export (zero export or a cap) cuts the sun to what the house uses when the home battery is full.
The live surplus (production - consumption) is then 0 although the sun has room, and the car would never start. The only
way to find out is to put a load on the system and see whether the production follows. So, with the setup option
``solar.export_limited`` set and only when everything says the sun is cut, the car charges at the lowest solar step and
the next planning runs judge it:

* ``probing``: the car charges at the lowest step. After the inverter's time to ramp up, what the sun does not cover
  (house + battery charging - production, over the window after the ramp) must be within a small band, else the test failed.
* ``riding``: the test worked. The car stays on its step (the normal surplus would stop it: with the car running the
  surplus is only its own draw) and tries the next step up (on the same number of phases) after it has run on this one
  for a while. Every planning run judges only the time since the last one. A step that bought power goes down to the step
  the sun covers and is not tried again for a while; no number to judge by, or the day's limit, ends the ride.
* ``cooldown``: a failed test. The car stops, the next test waits longer after every failure, and the failed tests may
  cost no more than ``CURTAILMENT_DAILY_WH`` of estimated energy a day.

Missing, stale or estimated readings never count as a success: they fail the test (at its worst-case cost). Nothing here
commands the charger: it only changes the amps the plan publishes. The state is in memory; only the day's cost and failures are
kept over a restart. Decided with the user:
the setup option is off by default, the daily cost limit is 0.5 kWh, and BattMind is the master when it is installed (its option
decides, this one is not shown).
"""
from __future__ import annotations

import datetime
import logging
import math

from ...const import (
    CHARGING_METHOD_ALWAYS,
    CURTAILMENT_BATTERY_FULL_LEVEL,
    CURTAILMENT_BATTERY_MAX_REPORT_SECONDS,
    CURTAILMENT_COOLDOWN_MINUTES,
    CURTAILMENT_COVERED_MAX_W,
    CURTAILMENT_COVERED_SHARE,
    CURTAILMENT_COVERED_W,
    CURTAILMENT_DAILY_WH,
    CURTAILMENT_FORECAST_MARGIN,
    CURTAILMENT_MAX_PLAN_GAP_MINUTES,
    CURTAILMENT_MAX_REPORT_SECONDS,
    CURTAILMENT_MIN_DRAW_SHARE,
    CURTAILMENT_MIN_WINDOW_SECONDS,
    CURTAILMENT_RAMP_GRACE_SECONDS,
    CURTAILMENT_STEP_BLOCK_MINUTES,
    CURTAILMENT_STEP_UP_MINUTES,
    POWERWALL_CHARGING_TRIGGER,
    SOLAR_PRODUCTION_TRIGGER,
)
from ..energy.power import ESTIMATED_KEY

_LOGGER = logging.getLogger(__name__)

IDLE = "idle"
PROBING = "probing"
RIDING = "riding"
COOLDOWN = "cooldown"
# why a test ended in a cooldown: it failed (the cooldown grows with the failures of the day), or the car did not start
COOLDOWN_FAILED = "failed"
COOLDOWN_NO_LOAD = "no_load"

# the worst case of a test that is not judged for a planning interval, in minutes (the grace and the shortest window)
MIN_TEST_MINUTES = (CURTAILMENT_RAMP_GRACE_SECONDS + CURTAILMENT_MIN_WINDOW_SECONDS) / 60.0


def covered_band(draw: float) -> float:
    """What the sun may leave uncovered of the car's draw and still count as covering it (W): 150 W or 15 % of the draw, but
    never over 200 W, which is less than the step of one amp on 1 phase: a step bought whole from the grid is never a success."""
    return min(max(CURTAILMENT_COVERED_W, CURTAILMENT_COVERED_SHARE * draw), CURTAILMENT_COVERED_MAX_W)


def judge_test(deficit: float | None, draw: float | None, step_w: float) -> str:
    """The verdict on a window of a car held at a step of step_w watt: ``ok``, ``fail`` (the sun did not follow: power was
    bought or taken from the home battery), ``no_load`` (the car does not draw its step: nothing to judge) or ``unknown``
    (a missing or malformed number is never a success).

    deficit: what the sun does not cover, house + battery charging - production (W, the car is in the house), draw: what
    the car drew (W)."""
    for value in (deficit, draw):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return "unknown"
    if draw < CURTAILMENT_MIN_DRAW_SHARE * step_w:  # the car hardly draws: it did not start, there is nothing to judge
        return "no_load"
    return "ok" if deficit <= covered_band(draw) else "fail"


def step_amps(step: dict) -> list:
    """The amps per phase of a step of ``charging_power_dict()``."""
    return [step["amp"] if phase < int(step["phase"]) else 0 for phase in range(3)]


class ControlCurtailment:
    """The curtailment test of the solar charging (state in memory, see the module text)."""

    # --- the setup option and gates ----------------------------------------------------------------------------------------

    def curtailment_enabled(self) -> bool:
        """There is solar, and the test is wanted. BattMind is the master when it is installed (it is the house part): its option
        "the system limits export" (the snapshot's export_limited) decides, True runs the test and False blocks it. Without
        BattMind (None) the same option of this integration's setup decides (a fixed setup, no switch: user decision)."""
        if not self.is_solar_configured():
            return False
        declared = getattr(self._snap, "export_limited", None)
        if declared is not None:
            return bool(declared)
        return self.config["solar"]["export_limited"] is True

    def _curtailment_blocked(self) -> str | None:
        """Why no test may run now (None: it may). These end a running test as well."""
        if not self.curtailment_enabled():
            return "off"
        if self.charger_hold_active():
            return "charger_test"
        if not self.solar_charging_enabled():
            return "solar_charging_off"
        # only a status that surely says plugged in; a charger that can only start and stop would charge at full power
        if self.charger_plugged is not True:
            return "unplugged"
        if getattr(self._snap, "charger_amps_steps", None) is False:
            return "no_current_steps"
        if self.manual_charging_enabled() or self.manual_charging_solar_enabled() or self.is_calculating_charging_loss():
            return "manual"
        if self.no_charging_modes_active() or self.charging_method() == CHARGING_METHOD_ALWAYS:
            return "other_rule"
        if not (self.is_entity_configured(self.config["charger"]["entity_ids"]["charger_power_entity_id"])
                and self.is_entity_configured(self.config["solar"]["entity_ids"]["production_entity_id"])
                and self.is_entity_configured(self.config["home"]["entity_ids"]["power_consumption_entity_id"])):
            return "no_sensors"
        level = self.battery_level(unknown=None)
        if level is None or level >= self.get_max_recommended_charge_limit_battery_level():
            return "not_needed"
        if self.grid_blocked_now():  # a failed test buys grid power
            return "quiet_hours"
        if self.current_hour_in_charge_hours():
            return "planned"
        return None

    def _curtailment_day(self) -> None:
        """The day's failures, cost and blocked steps start again at midnight."""
        today = self.now().date()
        if self.curtail_day != today:
            self.curtail_day = today
            self.curtail_failures = 0
            self.curtail_wh = 0.0
            self.curtail_blocked = {}
            self.curtail_no_load = 0

    def _curtailment_interval_hours(self) -> float:
        """The longest a window runs before it is judged, in hours: the plan runs at least every 15 minutes (the cron interval,
        or sooner on an event), and a test that starts between two runs is first judged at a run after the ramp-up and the shortest
        window: the interval and those minutes on top."""
        return (min(max(float(self.config["cron_interval"]), 1.0), CURTAILMENT_MAX_PLAN_GAP_MINUTES) + MIN_TEST_MINUTES) / 60.0

    def _curtailment_price_ok(self) -> bool:
        """Not in the day's most expensive hours, and only with known prices: a failed test buys power there at its worst price
        (the same guard as the wait before a stop)."""
        expensive = self.charge_hours.get("expensive_hours")
        return bool(expensive) and self.current_hour() not in expensive

    def _curtailment_forecast_ok(self, lowest_w: float) -> bool:
        """The forecast gives this hour room for the lowest step (the plan's surplus: the uncut sun after the house). No forecast
        row, no forecast sensor: no test (on a cloudy day the production is low for a reason)."""
        try:
            row = self.get_solar_kwh_forecast().get(self.current_hour())
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Curtailment test: no solar forecast: %s", err)
            return False
        return row is not None and float(row[0]) * 1000.0 >= lowest_w * CURTAILMENT_FORECAST_MARGIN

    def _curtailment_reading(self, start: datetime.datetime, end: datetime.datetime, aged: tuple = ("consumption", "production")) -> dict | None:
        """What the house, the sun, the home battery and the car did between start and end: None when a sensor has no number in
        the window, has not reported for too long, or a charger's most stood in for a missing reading. Never a number that was
        made up: power_values() would count a missing sensor as 0 W, which looks like a sun that covers everything.
        Raw states only: the hourly statistics would pull a part of an hour towards the whole hour's mean. ``aged``: the
        sensors that must have reported lately, a sensor without a report age counts as stale (the home battery's flow and an
        idle charger may only report on a change)."""
        home = self.config["home"]["entity_ids"]
        entities = {
            "consumption": home["power_consumption_entity_id"],
            "production": self.config["solar"]["entity_ids"]["production_entity_id"],
            "charger": self.config["charger"]["entity_ids"]["charger_power_entity_id"],
        }
        if self.is_powerwall_configured():
            entities["battery"] = home["powerwall_watt_flow_entity_id"]
        ages = getattr(self._snap, "report_ages", None) or {}
        with self.history.states_only():
            for name, entity_id in entities.items():
                if not self.is_entity_configured(entity_id):
                    return None
                age = ages.get(entity_id)
                if name in aged and (age is None or age > CURTAILMENT_MAX_REPORT_SECONDS):
                    return None
                try:
                    value = self.history.get_average_value(entity_id, start, end, convert_to="W", error_state=None)
                except Exception:  # noqa: BLE001
                    return None
                if value is None or isinstance(value, bool) or not math.isfinite(float(value)):
                    return None
            values = self.power_values(from_time_stamp=start, to_time_stamp=end)
        if values.get(ESTIMATED_KEY):
            return None
        deficit = values["power_consumption"] + values["powerwall_charging_consumption"] - values["solar_production"]
        return {"deficit": deficit, "draw": values["ev_used_consumption"], "solar": values["solar_production"], "charging": values["powerwall_charging_consumption"]}

    def _curtailment_start_blocked(self, lowest_w: float, lowest: list) -> str | None:
        """Why a test does not start now (None: it starts). Cheap gates first."""
        if not self._curtailment_price_ok():
            return "expensive_or_unknown_price"
        if sum(self.site_clamp(lowest)) <= 0:
            return "site_limit"
        if self.curtail_blocked.get(lowest_w, self.now()) > self.now():
            return "step_blocked"
        if self.curtail_wh + lowest_w * self._curtailment_interval_hours() > CURTAILMENT_DAILY_WH:
            return "day_limit"
        if self.is_powerwall_configured():
            level = self.measured_powerwall_battery_level()
            level_age = (getattr(self._snap, "report_ages", None) or {}).get(self.config["home"]["entity_ids"]["powerwall_battery_level_entity_id"])
            if level is None or level < CURTAILMENT_BATTERY_FULL_LEVEL or level_age is None or level_age > CURTAILMENT_BATTERY_MAX_REPORT_SECONDS:
                return "battery_not_full"
        if not self._curtailment_forecast_ok(lowest_w):
            return "no_room_in_forecast"
        # the sun is up and pinned to the load
        now = self.now()
        reading = self._curtailment_reading(now - datetime.timedelta(minutes=max(float(self.config["cron_interval"]), 5.0)), now, aged=("consumption", "production"))
        if reading is None:
            return "no_reading"
        # the sun gives what the house uses, or a little more than that (an export cap): less than the lowest step, or the plain
        # surplus would have started the car; the house using more than the sun gives is no cut sun
        if reading["solar"] < SOLAR_PRODUCTION_TRIGGER or not -lowest_w <= reading["deficit"] <= CURTAILMENT_COVERED_W:
            return "not_pinned"
        if self.is_powerwall_configured() and reading["charging"] >= POWERWALL_CHARGING_TRIGGER:
            return "battery_charging"
        return None

    # --- the decision ----------------------------------------------------------------------------------------------

    def curtailment_amps(self, amps: list) -> list:
        """The amps of the solar decision (``amps``: what the surplus gives) with the curtailment test: the same amps when
        nothing is tested, else the amps of the step the test holds the car at (0 A: the test failed, the car stops). Called
        once per plan, before the rules. The rule that uses the amps calls curtailment_used()."""
        self.curtail_text = ""
        self.curtail_used = False
        self.curtail_stopped = False
        self._curtailment_day()
        reason = self._curtailment_blocked()
        if reason is not None:
            self._curtailment_leave(reason)
            return amps
        now = self.now()
        if self.curtail_state == COOLDOWN:
            if self.curtail_until is not None and now >= self.curtail_until:
                self.curtail_state = IDLE
            else:
                minutes = max(int(math.ceil((self.curtail_until - now).total_seconds() / 60.0)), 1) if self.curtail_until else 0
                self.curtail_text = self.t("ui.charge_if_needed.curtailment_cooldown", minutes=minutes)
                return amps
        if self.curtail_state == IDLE:
            return self._curtailment_start(amps) if sum(amps) <= 0 else amps
        return self._curtailment_continue(amps)

    def _curtailment_start(self, amps: list) -> list:
        power_dict = self.charging_power_dict()
        if not power_dict:
            return amps
        lowest_w = min(power_dict)
        lowest = step_amps(power_dict[lowest_w])
        reason = self._curtailment_start_blocked(lowest_w, lowest)
        self.curtail_reason = reason
        if reason == "day_limit":
            self.curtail_text = self.t("ui.charge_if_needed.curtailment_day_limit", kwh=round(CURTAILMENT_DAILY_WH / 1000.0, 1))
        if reason is not None:
            return amps
        self.curtail_state = PROBING
        self.curtail_since = self.now()
        self.curtail_judged = None
        self.curtail_good_w = None
        self.curtail_step_w = lowest_w
        self.curtail_text = self.t("ui.charge_if_needed.curtailment_probing", watt=int(lowest_w))
        _LOGGER.debug("Solar curtailment test: charging at %s W to see whether the inverter holds back solar power", int(lowest_w))
        return lowest

    def _curtailment_continue(self, amps: list) -> list:
        """A test or a ride is running: judge the time since the car was put on its step (or since the last judgement), and
        decide the next step."""
        power_dict = self.charging_power_dict()
        step = power_dict.get(self.curtail_step_w)
        if step is None:  # the steps changed under it (settings)
            self._curtailment_leave("steps_changed")
            return amps
        if not self._curtailment_price_ok():  # an expensive hour has begun: a failed step would buy power at its worst price
            self._curtailment_leave("expensive_or_unknown_price")
            return amps
        step_w = self.curtail_step_w
        ride = step_amps(step)
        voltage = self.config["charger"]["power_voltage"]
        # the surplus alone carries more than the car is held at: the normal solar charging takes over, nothing to test
        if sum(amps) * voltage > sum(ride) * voltage + 1.0:
            self._curtailment_leave("surplus")
            return amps
        now = self.now()
        # the first window starts when the inverter has had its time to ramp up; the next ones where the last one ended
        begin = self.curtail_since + datetime.timedelta(seconds=CURTAILMENT_RAMP_GRACE_SECONDS) if self.curtail_since else None
        if begin is not None and self.curtail_judged is not None:
            begin = max(begin, self.curtail_judged)
        window = self._minutes_since(begin)
        if window is None or window * 60.0 < CURTAILMENT_MIN_WINDOW_SECONDS:
            return self._curtailment_hold(ride, step_w)  # too early to judge: the inverter has not had its time
        reading = self._curtailment_reading(begin, now)
        verdict = judge_test(None if reading is None else reading["deficit"], None if reading is None else reading["draw"], step_w)
        # what a failed window cost: the energy the car drew that the sun did not cover, from where the last judgement ended (the
        # first one: from the start, so the ramp-up counts too). A step that works costs nothing here (user decision: the day's
        # limit is for failed tests)
        hours = (self._minutes_since(self.curtail_judged or self.curtail_since) or 0.0) / 60.0
        cost = 0.0
        if verdict == "fail":
            priced = reading
            if self.curtail_judged is None:  # the first window: the ramp-up is priced at what the car drew and the sun did not cover then
                priced = self._curtailment_reading(self.curtail_since, now, aged=()) or reading
            cost = min(max(priced["deficit"], 0.0), priced["draw"]) * hours
        elif verdict == "unknown":
            cost = step_w * hours  # no number, or none to trust: the worst case
        self._curtailment_count(cost)
        if verdict == "no_load":
            _LOGGER.info("Solar curtailment test: the car does not draw %s W, nothing to judge", int(step_w))
            return self._curtailment_end(COOLDOWN_NO_LOAD)
        if self.curtail_wh >= CURTAILMENT_DAILY_WH:
            _LOGGER.info("Solar curtailment test: the day's limit of %s Wh is reached", int(CURTAILMENT_DAILY_WH))
            if verdict != "ok":
                self._curtailment_count(0.0, failed=True)
            self._curtailment_leave("day_limit")
            return amps
        if verdict == "ok":
            if self.curtail_state == PROBING:
                _LOGGER.info("Solar curtailment test worked: the sun follows the car at %s W", int(step_w))
            self.curtail_state = RIDING
            self.curtail_no_load = 0
            self.curtail_good_w = step_w
            self.curtail_judged = now
            return self._curtailment_step_up(power_dict, ride, step_w, self._minutes_since(self.curtail_since) or 0.0)
        # the sun did not follow, or there is no number to tell: power was bought or taken from the home battery
        if self.curtail_state == RIDING and verdict == "fail":
            # a step that did not work: down to the step the sun does cover (its watts the car drew minus what it left uncovered),
            # and not this one again for a while
            covered = reading["draw"] - max(reading["deficit"], 0.0)
            # measured watts against nominal steps: the band of the car's draw is the room between them
            lower = [key for key in sorted(power_dict) if key < step_w and key <= covered + covered_band(reading["draw"])]
            if not lower and self.curtail_good_w is not None and self.curtail_good_w < step_w:
                lower = [self.curtail_good_w]  # the step that was judged to work
            if lower:
                self.curtail_blocked[step_w] = now + datetime.timedelta(minutes=CURTAILMENT_STEP_BLOCK_MINUTES)
                self.curtail_step_w = lower[-1]
                self.curtail_since = now
                self.curtail_judged = None
                _LOGGER.info("Solar curtailment ride: %s W bought power (about %s Wh), down to %s W", int(step_w), int(cost), int(lower[-1]))
                return self._curtailment_hold(step_amps(power_dict[lower[-1]]), lower[-1])
        self._curtailment_count(0.0, failed=True)
        _LOGGER.info(
            "Solar curtailment test failed (%s): about %s Wh bought today %s of %s Wh", verdict, int(cost), int(self.curtail_wh), int(CURTAILMENT_DAILY_WH)
        )
        return self._curtailment_end(COOLDOWN_FAILED)

    def _curtailment_count(self, cost: float, failed: bool = False) -> None:
        """The day's cost (estimated Wh) and failures, kept over a restart (``curtailment_runtime()``)."""
        if cost > 0:
            self.curtail_wh += cost
        if failed:
            self.curtail_failures += 1
        if cost > 0 or failed:
            self.mark_dirty("runtime")

    def _curtailment_hold(self, ride: list, step_w: float) -> list:
        """The car stays on its step."""
        key = "curtailment_probing" if self.curtail_state == PROBING else "curtailment_riding"
        self.curtail_text = self.t(f"ui.charge_if_needed.{key}", watt=int(step_w))
        return ride

    def _curtailment_step_up(self, power_dict: dict, ride: list, step_w: float, elapsed: float) -> list:
        """The test worked: stay, or try the next step after the car has run on this one for a while. Never to another number
        of phases (that switch is the damping's to make), and never when a failed step could cost more than the day has left."""
        higher = [key for key in sorted(power_dict) if key > step_w]
        if elapsed >= CURTAILMENT_STEP_UP_MINUTES and higher and self._curtailment_price_ok():
            next_w = higher[0]
            amps = step_amps(power_dict[next_w])
            same_phases = int(power_dict[next_w]["phase"]) == int(power_dict[step_w]["phase"])
            room = next_w <= float(self.config["solar"]["inverter_discharging_power_limit"]) and sum(self.site_clamp(amps)) >= sum(amps)
            # the worst case of the step: all of it bought for a planning interval
            risk = self.curtail_wh + next_w * self._curtailment_interval_hours()
            if same_phases and room and risk <= CURTAILMENT_DAILY_WH and self.curtail_blocked.get(next_w, self.now()) <= self.now():
                self.curtail_step_w = next_w
                self.curtail_since = self.now()
                self.curtail_judged = None
                _LOGGER.info("Solar curtailment ride: trying %s W", int(next_w))
                return self._curtailment_hold(amps, next_w)
        return self._curtailment_hold(ride, step_w)

    def _curtailment_end(self, kind: str) -> list:
        """A failed test (or a car that did not start): the car stops and the next test waits. 0 A, and the hold of the solar
        stop is not used (it would keep buying power at the lowest step)."""
        if kind == COOLDOWN_FAILED:
            count = self.curtail_failures
        else:  # a car that does not start (its own limit or schedule): the wait grows, but it costs nothing
            self.curtail_no_load += 1
            count = self.curtail_no_load
        minutes = CURTAILMENT_COOLDOWN_MINUTES[min(max(count, 1) - 1, len(CURTAILMENT_COOLDOWN_MINUTES) - 1)]
        self.curtail_state = COOLDOWN
        self.curtail_until = self.now() + datetime.timedelta(minutes=minutes)
        self.curtail_since = self.curtail_step_w = self.curtail_judged = None
        self.curtail_stopped = True
        self.curtail_text = self.t("ui.charge_if_needed.curtailment_cooldown", minutes=minutes)
        return [0.0, 0.0, 0.0]

    def _curtailment_leave(self, reason: str) -> None:
        """A running test ends without a verdict of its own (a gate closed, the surplus took over, the plan did not use the amps,
        the day's limit): no failure, no cooldown. A cooldown that runs stays. The car then stops, unless the surplus carries
        it (see _curtailment_continue): the wait before a solar stop would keep it on the lowest step, on bought power, for
        the very test that no longer applies."""
        if self.curtail_state in (PROBING, RIDING):
            _LOGGER.debug("Solar curtailment test ended without a verdict: %s", reason)
            self.curtail_state = IDLE
            self.curtail_since = self.curtail_step_w = self.curtail_judged = None
            self.curtail_stopped = reason != "surplus"
        self.curtail_reason = reason

    def curtailment_used(self) -> None:
        """The rule of the plan took the amps of curtailment_amps() (called from the solar rule)."""
        self.curtail_used = True

    def curtailment_finish(self) -> None:
        """End of a plan: a test whose amps no rule used (something else decided, an error) is over, the car did not charge on it."""
        if self.curtail_state in (PROBING, RIDING) and not self.curtail_used:
            self._curtailment_leave("not_used")

    def curtailment_reset(self) -> None:
        """The test broke (an exception in the plan): it ends with a cooldown, the car stops, and the plan goes on without it."""
        was_running = self.curtail_state in (PROBING, RIDING)
        self.curtail_state = COOLDOWN
        self.curtail_until = self.now() + datetime.timedelta(minutes=CURTAILMENT_COOLDOWN_MINUTES[0])
        self.curtail_since = self.curtail_step_w = self.curtail_judged = self.curtail_good_w = None
        self.curtail_stopped = was_running  # only a car that was on the test stops with it
        self.curtail_used = False
        self.curtail_text = ""

    def curtailment_runtime(self) -> dict | None:
        """The day's cost and failures for the runtime state: a restart or a reload does not give the day's limit back."""
        if self.curtail_day is None:
            return None
        return {"day": self.curtail_day.isoformat(), "wh": round(self.curtail_wh, 1), "failures": self.curtail_failures}

    def curtailment_restore(self, saved) -> None:
        """Read what curtailment_runtime() saved. Only today's counts; anything malformed is left out."""
        if not isinstance(saved, dict):
            return
        try:
            day = datetime.date.fromisoformat(saved["day"])
            wh, failures = float(saved["wh"]), int(saved["failures"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        if day != self.now().date() or not math.isfinite(wh) or wh < 0 or failures < 0:
            return
        self.curtail_day, self.curtail_wh, self.curtail_failures = day, wh, failures
