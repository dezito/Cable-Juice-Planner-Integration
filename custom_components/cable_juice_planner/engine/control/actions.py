"""Charging amps and the commands to the charger."""
from __future__ import annotations

import datetime
import logging

from ...const import SOLAR_PHASE_UP_EARLY_SECONDS, SOLAR_PHASE_UP_MIN_MINUTES
from ...utils.helpers import get_closest_key, minutes_between, reset_datetime, to_local_datetime

_LOGGER = logging.getLogger(__name__)


class ControlActions:
    """Charging amps and the commands to the charger."""

    def charging_power_dict(self) -> dict[float, dict]:
        """watt -> {amp, phase, watt}: 1 phase from the single phase min to max amps, then all
        phases from the three phase min amps where that is more than 1 phase can give."""
        solar = self.config["solar"]
        charger = self.config["charger"]
        power_dict = {}
        if float(solar["charging_single_phase_max_amp"]) > 0.0:
            for i in range(int(solar["charging_single_phase_min_amp"]), int(solar["charging_single_phase_max_amp"]) + 1):
                watt = float(i) * charger["power_voltage"]
                power_dict[watt] = {"amp": float(i), "phase": 1.0, "watt": watt}
        max_single_phase_watt = max(power_dict.keys()) if power_dict else 0.0
        for i in range(int(solar["charging_three_phase_min_amp"]), int(charger["charging_max_amp"]) + 1):
            watt = float(i) * (charger["power_voltage"] * charger["charging_phases"])
            if max_single_phase_watt < watt or max_single_phase_watt == 0.0:
                power_dict[watt] = {"amp": float(i), "phase": charger["charging_phases"], "watt": watt}
        return power_dict

    def solar_min_watt(self) -> float:
        """The lowest power this car charges the sun with: volt x amps x phases of its first step."""
        return min((watt for watt in self.charging_power_dict() if watt > 0.0), default=float(self.max_watt_charging))

    def charging_amps_table(self) -> str | None:
        """Explanation and markdown table of the solar charging steps (None without solar).

        calc_charging_amps picks the step closest to the available power (surplus plus the allowed
        grid power), so a step starts halfway between it and the step below. The schedule always
        passes the inverter limit as max_allowed, so steps above it are never chosen and are left out.
        """
        if not self.is_solar_configured():
            return None
        solar = self.config["solar"]
        power_dict = self.charging_power_dict()
        if not power_dict:
            return None
        allow = float(solar["allow_grid_charging_above_solar_available"])
        t = self.t
        below = min(power_dict) - 50.0
        limit = max(float(solar["inverter_discharging_power_limit"]), below)
        shown = sorted(k for k in power_dict if k <= limit)
        lines = [t("ui.charging_amps.explanation", allow=f"{allow:+.0f}" if allow else "0"), ""]
        wait_minutes = int(self.solar_phase_up_wait().total_seconds() // 60)
        if len({power_dict[key]["phase"] for key in shown}) > 1:
            lines += [t("ui.charging_amps.phase_wait", minutes=wait_minutes), ""]
        lines += [t("ui.charging_amps.start_stop_wait", minutes=wait_minutes), ""]
        lines += [
            f"| {t('ui.charging_amps.surplus_from')} | {t('ui.charging_amps.amps')} | {t('ui.charging_amps.phases')} | {t('ui.charging_amps.power')} |",
            "|---:|---:|---:|---:|",
            "| – | 0 A | – | 0 W |",
        ]
        for key in shown:
            step = power_dict[key]
            start = (below + key) / 2 - allow
            lines.append(f"| {start:.0f} W | {int(step['amp'])} A | {int(step['phase'])} | {int(step['watt'])} W |")
            below = key
        return "\n".join(lines)

    def charging_amps_report(self) -> str:
        """The startup log text: the solar steps, or the maximum charging power without solar."""
        if table := self.charging_amps_table():
            return table
        charger = self.config["charger"]
        return f"Max charging: {charger['charging_max_amp']}A {charger['charging_phases']} phase = {self.max_watt_charging}W"

    def calc_charging_amps(self, power=0.0, max_allowed=None):
        charger = self.config["charger"]
        power = float(power)
        power_dict = self.charging_power_dict()
        min_watt = min(power_dict.keys()) - 50.0
        power_dict[min_watt] = {"amp": 0.0, "phase": charger["charging_phases"], "watt": 0.0}
        if max_allowed is not None and min_watt > max_allowed:
            _LOGGER.warning("Max allowed watt %s is lower than minimum watt in powerDict %s, setting max allowed to %s", max_allowed, min_watt, min_watt)
            max_allowed = min_watt

        output = get_closest_key(power, power_dict, max_allowed=max_allowed)
        phase_1 = phase_2 = phase_3 = 0
        if output["phase"] >= 1.0:
            phase_1 = output["amp"]
        if output["phase"] >= 2.0:
            phase_2 = output["amp"]
        if output["phase"] == 3.0:
            phase_3 = output["amp"]
        return [phase_1, phase_2, phase_3, output["watt"]]

    def _solar_planning_interval(self) -> int:
        """Minutes between the planning runs: the chosen interval, but they run at least every 15 minutes."""
        return min(int(self.config["cron_interval"]), 15)

    def solar_phase_up_wait(self) -> datetime.timedelta:
        """How long the solar surplus must keep asking for more phases before the car goes from 1 phase to them."""
        return datetime.timedelta(minutes=max(2 * self._solar_planning_interval(), SOLAR_PHASE_UP_MIN_MINUTES))

    def damp_solar_phases(self, amps: list) -> list:
        """The amps of a solar decision, without switching back and forth between 1 and 3 phases.

        A surplus near the boundary would switch the phases at every plan. From 1 phase to more of them the surplus must
        have asked for it for solar_phase_up_wait(); until then the car stays on the highest 1 phase step (the rest of
        the surplus is sold). Down to 1 phase is at once: staying on more phases would buy grid power. Only the solar
        decision is damped; a plan without one ends it (end_solar_phase_wait). The load balancing limits the result.
        With the switch solar_phase_damping off the amps are returned as they are, and only the phases are followed, so
        that turning it on starts from what the car is on.
        """
        self.solar_phases_decided = True
        phases = sum(1 for value in amps if value > 0)
        # the time of the last solar decision is kept with the switch off too: the start and stop damping needs it
        if self._solar_long_gap(self.solar_phases_decided_at):
            self.solar_phases_up_since = None
        self.solar_phases_decided_at = self.now()
        if self.switch_state("solar_phase_damping", error_state="on") != "on":
            self.solar_phases = phases
            self.solar_phases_up_since = None
            return amps
        if phases > 1 and self.solar_phases == 1:
            if self.solar_phases_up_since is None:
                self.solar_phases_up_since = self.now()
            if not self._solar_wait_over(self.solar_phases_up_since):
                held = [max(step["amp"] for step in self.charging_power_dict().values() if step["phase"] == 1.0), 0, 0]
                # never hold a current the load balancing turns into nothing while the plan's own gets through: on a
                # shared circuit the car ahead decides the phases
                if sum(self.site_clamp(held)) > 0 or sum(self.site_clamp(amps)) <= 0:
                    return held
        self.solar_phases = phases
        self.solar_phases_up_since = None
        return amps

    def end_solar_phase_wait(self) -> None:
        """Something else than the solar surplus decides the current: the next solar decision has nothing to switch from."""
        self.solar_phases = 0
        self.solar_phases_up_since = None

    def _solar_long_gap(self, last) -> bool:
        """Whether so long has passed since `last` that the runs say nothing about the time between them
        (_minutes_since counts real minutes, also across a change of the clock)."""
        minutes = self._minutes_since(last)
        return minutes is not None and minutes > 2 * self._solar_planning_interval() + 1

    def _solar_wait_over(self, since) -> bool:
        """Whether solar_phase_up_wait() (the one wait of the solar damping) has passed since `since`."""
        return self._minutes_since(since) * 60 >= self.solar_phase_up_wait().total_seconds() - SOLAR_PHASE_UP_EARLY_SECONDS

    # solar_start_stop_damping: the car is not stopped and started at every dip of the surplus (user decision: wait before
    # the stop, which can buy grid power, and before the start after it). Only too little surplus is waited out: every
    # other decision stops or starts at once, and a plan that uses none of this forgets it (end_solar_start_stop).

    def solar_start_stop_damping_enabled(self) -> bool:
        return self.switch_state("solar_start_stop_damping", error_state="on") == "on"

    def solar_lowest_step_amps(self) -> list:
        """The amps per phase of the lowest solar step: what is charged with while waiting, so the least is bought."""
        power_dict = self.charging_power_dict()
        step = power_dict[min(power_dict)]
        return [step["amp"] if phase < int(step["phase"]) else 0 for phase in range(3)]

    def solar_stop_hold(self) -> list | None:
        """The surplus is under the lowest step: the amps to keep charging with for now, None to stop.

        Only right after the car charged on the surplus, and never in the day's most expensive hours (waiting buys grid
        power there at its worst price; hours that are not known count as expensive). The wait runs from the first dip:
        surplus in between does not start it again unless it lasts (_solar_surplus_back)."""
        if not self.solar_start_stop_damping_enabled() or self.solar_phases <= 0 or self._solar_long_gap(self.solar_phases_decided_at):
            return None
        # a charger the automation cannot set the current of would charge at full power while waiting, mostly on bought power
        if getattr(self._snap, "charger_amps_steps", None) is False:
            return None
        # it must really have charged: the load balancing may have given it nothing, then and now
        lowest = self.solar_lowest_step_amps()
        if sum(self.current_charging_amps) <= 0 or sum(self.site_clamp(lowest)) <= 0:
            return None
        expensive = self.charge_hours.get("expensive_hours")
        if not expensive or self.current_hour() in expensive:  # empty: no price of the day is known
            return None
        self.solar_back_since = None
        if self.solar_hold_since is None:
            self.solar_hold_since = self.now()
        if self._solar_wait_over(self.solar_hold_since):
            return None
        self.solar_stop_state_used = True
        return self.damp_solar_phases(lowest)

    def _solar_surplus_back(self) -> None:
        """Surplus again after a wait before a stop began: that wait starts afresh only once the surplus has lasted the
        wait too. A single run of sun must not buy another one (a flickering surplus would keep the car on grid power)."""
        if self.solar_hold_since is None:
            return
        if self.solar_back_since is None or self._solar_long_gap(self.solar_phases_decided_at):
            self.solar_back_since = self.now()
        if self._solar_wait_over(self.solar_back_since):
            self.solar_hold_since = self.solar_back_since = None
        else:
            self.solar_stop_state_used = True

    def solar_surplus_stop(self) -> None:
        """Too little surplus and no (more) hold: when the car charged on it just before, or has not started since it
        stopped for it, the next start waits. Call before damp_solar_phases() forgets what the car charged on."""
        self.solar_hold_since = None
        if not self.solar_start_stop_damping_enabled():
            return
        if self.solar_phases > 0:
            self.solar_stopped_at = self.now()
        if self.solar_stopped_at is not None:
            self.solar_start_since = None
            self.solar_stop_state_used = True

    def solar_start_waiting(self) -> bool:
        """There is surplus: whether the car still waits for it to last, after a stop for too little of it today."""
        if not self.solar_start_stop_damping_enabled():
            return False
        self._solar_surplus_back()
        if self.solar_stopped_at is None or self.solar_stopped_at.date() != self.now().date():
            return False
        if self.solar_start_since is None or self._solar_long_gap(self.solar_start_checked_at):
            self.solar_start_since = self.now()
        self.solar_start_checked_at = self.now()
        if self._solar_wait_over(self.solar_start_since):
            return False
        self.solar_stop_state_used = True
        return True

    def end_solar_start_stop(self) -> None:
        """Forget a hold and a stop: something else than the surplus decides, or the car charges on it again."""
        self.solar_back_since = None
        self.solar_hold_since = None
        self.solar_stopped_at = None
        self.solar_start_since = None

    def _max_amps(self) -> list:
        charger = self.config["charger"]
        return [charger["charging_max_amp"]] * int(charger["charging_phases"])

    def _stop_circuit_amps(self) -> list:
        """The circuit limit published with a stop: open (the max), or 0 A when the user said this charger is alone on its
        circuit (option ``close_circuit_on_stop``, only an explicit True counts).

        Easee resets the charger's own current limit at every plug-in, but not the circuit's, so a closed circuit keeps a car
        that starts by itself from charging until the plan asks for it (a charge publishes the circuit again, before the start).
        Never closed for a charger linked to others on a circuit of the load balancing: the site decides that circuit (the sum
        of its cars), and a charger CJP has no car for may need it. Not known counts as linked (``Snapshot.circuit_linked``).
        """
        linked = True if self._snap is None else self._snap.circuit_linked
        if self.config["charger"].get("close_circuit_on_stop") is not True or linked is not False:
            return self._max_amps()
        return [0.0] * int(self.config["charger"]["charging_phases"])

    def set_sensor_charging_amps(self, phase_1=0, phase_2=0, phase_3=0, watt=0.0) -> None:
        self.set_state("charger_phase_1_amps", phase_1)
        self.set_state("charger_phase_2_amps", phase_2)
        self.set_state("charger_phase_3_amps", phase_3)
        self.set_state("charging_watts", watt)
        # also on the action sensor: an automation only needs that one entity
        for i, value in enumerate((phase_1, phase_2, phase_3), start=1):
            self.set_attr("charger_action", f"phase_{i}_amps", int(value))

    def set_charger_phase_limits(self, circuit_amps=None, charger_amps=None) -> None:
        if (held := self.charger_hold_amps()) is not None:
            # the test of the automation holds a current: the plan's amps wait (the load balancing below still limits it).
            # A held stop leaves the circuit open, like the plan's stop: only the charger's own stop steps can pass it
            charger_amps = held
            circuit_amps = held if sum(held) > 0 else self._max_amps()
        circuit_amps = self._max_amps() if circuit_amps is None else circuit_amps
        charger_amps = self._max_amps() if charger_amps is None else charger_amps
        if self.site_active():
            circuit_amps, charger_amps = self._apply_site_limit(list(circuit_amps), list(charger_amps))
        elif held is not None and self._charger_hold.get("site_stop"):
            # the site is gone (unloaded or reloaded) during a hold: its stop no longer applies to the held amps
            self._charger_hold["site_stop"] = False
            self._publish_charger_action()
        for entity_id in self.config["charger"]["entity_ids"].values():
            if isinstance(entity_id, str) and self.is_entity_configured(entity_id):
                self.is_entity_available(entity_id)
        self.set_circuit_phase_limits(*circuit_amps)
        self.set_charger_charging_amps(*charger_amps)

    def _apply_site_limit(self, circuit_amps: list, charger_amps: list) -> tuple[list, list]:
        """Load balancing: never ask for more than the site has left for this car."""
        circuit_amps = (circuit_amps + [0, 0, 0])[:3]
        charger_amps = (charger_amps + [0, 0, 0])[:3]
        self.requested_circuit_amps = list(circuit_amps)
        self.requested_charger_amps = list(charger_amps)
        limited = self.site_clamp(charger_amps)
        text = self.site_text(charger_amps, limited)
        stopped = sum(charger_amps) > 0 and sum(limited) <= 0
        held = self._charger_hold if self.charger_hold_active() else None
        if held is None:  # the charger test holds its own current
            self.notify_site_limit([int(a) for a in charger_amps], list(limited), stopped)
        if limited != [int(a) for a in charger_amps]:
            _LOGGER.info("Site limit: %s A -> %s A per phase", [int(a) for a in charger_amps], limited)
            # the circuit allows exactly the limited current: never above what the site has, and never below the charger's
            # own (a 3 phase solar step of 6 A moved to 1 phase is 16 A there, and a circuit left at 6 A would hold it back)
            circuit_amps = list(limited)
            if stopped and held is None and self.charger_action == "charge":
                self.stop_charging()
        if held is not None and bool(held.get("site_stop")) != stopped:
            # a held charge the site has no current for is published as stop, like the plan's (a blueprint starts the charger
            # on "charge" also with 0 A), and as charge again when the site has current. Decided on every limit, also by the
            # site's own job, which publishes nothing else
            held["site_stop"] = stopped
            self._publish_charger_action()
        self.set_attr("charger_action", "site_limited", bool(text))
        self.set_attr("charger_action", "site_available", [int(a) for a in self.site_live_amps() or [0, 0, 0]])
        if text != self.site_charging_text:
            self.site_charging_text = text
            if self.last_charging_rule_text:
                self.set_charging_rule(self.last_charging_rule_text, fresh=False)
        return circuit_amps, limited

    def set_circuit_phase_limits(self, phase_1=0, phase_2=0, phase_3=0) -> None:
        """The circuit limit for chargers with dynamic circuit limits (Easee master)."""
        phases = [int(phase_1), int(phase_2), int(phase_3)]
        if phases != self.current_circuit_amps:
            _LOGGER.debug("Circuit phase limits %s/%s/%s", *phases)
        self.current_circuit_amps = phases
        for i, value in enumerate(phases, start=1):
            self.set_attr("charger_action", f"circuit_phase_{i}_amps", value)

    def set_charger_charging_amps(self, phase_1=0, phase_2=0, phase_3=0, watt=0.0) -> None:
        phases = [int(phase_1), int(phase_2), int(phase_3)]
        watt = sum(phases) * self.config["charger"]["power_voltage"]
        self.set_sensor_charging_amps(*phases, watt)
        if phases != self.current_charging_amps:
            _LOGGER.info("Charger amps %s/%s/%s (%sW)", *phases, watt)
        self.current_charging_amps = phases
        self.run_step("noting the current for the analysis", self.departure_note_current)  # (analysis/departures.py)
        full = (
            sum(1 for amps in phases if amps > 0) == int(self.config["charger"]["charging_phases"])
            and max(phases) >= int(self.config["charger"]["charging_max_amp"])
        )
        if not full:
            self.full_current_since = None
        elif self.full_current_since is None:
            self.full_current_since = self.now()

    def _publish_charger_action(self) -> None:
        held = self.charger_hold_action()
        self.set_state("charger_action", held or self.charger_action)
        self.set_attr("charger_action", "charger_enabled", True if held else self.charger_enabled)
        self.set_attr("charger_action", "stop_request", self.charger_stop_request)
        if held:
            # the rule says what the test publishes, also when the load balancing turns the held charge into a stop
            self._charger_test_rule()

    def start_charging(self, entities=None, force=False) -> None:
        """Charge (or with entities=['enabled']: only enable the charger)."""
        if self.charger_hold_active():
            return  # the test of the automation decides what is published; the plan runs again when it ends
        if entities == ["enabled"]:
            self.charger_enabled = True
        else:
            if self.charger_action != "charge":
                _LOGGER.info("Charger action: charge")
            self.charger_action = "charge"
            self.charger_enabled = True
        self._publish_charger_action()

    def stop_charging(self, entities=None, force=False) -> None:
        """Stop charging (with entities=['enabled']: disable the charger).

        force: it charges although it should not (e.g. the car or charger started by itself
        when it was plugged in). The action is often stop already, so nothing would change
        for the charger automation: stop_request is counted up, and the blueprint sends
        stop (or disable) once more.
        """
        if self.charger_hold_active():
            return  # the test of the automation decides what is published; the plan runs again when it ends
        if force:
            self.charger_stop_request += 1
            _LOGGER.info("Charger action: stop again (request %s)", self.charger_stop_request)
        if entities == ["enabled"]:
            if self.charger_enabled:
                self.charger_stopped_at = self.now()
            self.charger_enabled = False
        else:
            if self.charger_action != "stop":
                _LOGGER.info("Charger action: stop")
                self.charger_stopped_at = self.now()
            self.charger_action = "stop"
        self._publish_charger_action()

    def publish_charging_limit(self, value) -> None:
        """Publish the wanted charging limit of the car when it can be charged.

        Nothing is sent to the car integration: the user's automation (the charger
        blueprint) sets the limit from sensor.<prefix>_charging_limit.
        """
        if not self.is_ev_configured() or self.charger_guest():
            return  # a guest's car is not this car: its limit is not set
        if not self.ready_to_charge():
            return
        if self.sensor_states.get("charging_limit") != value:
            _LOGGER.info("Car charging limit: %s", value)
        self.set_state("charging_limit", value)
        # also on the action sensor, so the charger automation only needs that entity
        self.set_attr("charger_action", "charging_limit", value)

    def wake_up_ev(self) -> None:
        if not self.is_ev_configured() or self.charger_guest():
            return
        if minutes_between(self.last_wake_up_datetime, self.now()) <= 14:
            _LOGGER.debug("Wake up call already called")
            return
        last_update_entity = self.config["ev_car"]["entity_ids"]["last_update_entity_id"]
        if self.is_entity_available(last_update_entity):
            # a timestamp sensor has an offset (UTC): in Home Assistant's time zone, like now()
            last_update = to_local_datetime(self.get_state(last_update_entity, error_state=reset_datetime()), self._snap.tz if self._snap else None)
            if not isinstance(last_update, datetime.datetime):
                # no readable time: the last update is unknown, so the car cannot be assumed to be awake
                _LOGGER.warning("The car's last update %s is not a time, waking the car up", last_update)
            elif minutes_between(last_update, self.now()) <= 14:
                _LOGGER.debug("Ev already updated, skipping wake up call")
                return
        self.last_wake_up_datetime = self.now()
        self.fire_ev_request("wake_up")
