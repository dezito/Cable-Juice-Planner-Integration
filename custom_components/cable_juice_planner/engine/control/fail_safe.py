"""The fail-safe of a failed plan: the car charges at max, whatever else breaks.

What made the plan fail can make a step of the fail-safe fail too. So every step stands alone (``run_step``): a failure is logged
and the next step runs. The steps that decide what the charger does (the action and the current) have a simple way too, which only
writes what is published. The next interval tries all of it again.

Max is never more than the load balancing has for this car: its fuse is the house's, and the current published here is what keeps
the cars within it. A share that cannot be read is no current until it can (the rule of the load balancing for a house it knows
nothing of), never the charger's maximum.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Callable

from ...utils.formatting import emoji_parse
from ...utils.helpers import float_or_none

_LOGGER = logging.getLogger(__name__)

FAIL_SAFE = "fail-safe: "


def _whole(amps) -> list[int]:
    return ([int(value) for value in amps] + [0, 0, 0])[:3]


class ControlFailSafe:
    """The steps of the fail-safe."""

    # the steps that failed the last time they ran: each is logged once, until it works again. Replaced, never changed in place
    # (a shadow plan runs on a shallow copy of the engine)
    _failed_steps: frozenset[str] = frozenset()
    # the names of the steps that run now, before the name of a step inside them
    _inside: str = ""
    # the mode "error" of the planner that keeps failing: not published yet (None), published now (True), published before (False)
    _error_mode: bool | None = None
    # the rule the fail-safe set last: only that one is replaced when the load balancing changes the current between two plans
    _fail_safe_rule_set: str | None = None

    def run_step(self, name: str, step: Callable, fallback: Callable | None = None) -> bool:
        """Run a step that must not take the ones after it down. False when it failed; the fallback has run then. A cancellation
        and a shutdown are no failure (no Exception) and go on up."""
        name = self._inside + name
        simple = f"{name}, the simple way"
        try:
            self._run_inside(name, step)
        except Exception:  # noqa: BLE001 - any failure: what comes after this step matters more
            if name in self._failed_steps:
                _LOGGER.debug("Failed again: %s", name, exc_info=True)
            else:
                self._failed_steps = self._failed_steps | {name}
                _LOGGER.exception("Failed: %s (the rest goes on, and it is tried again next time; not logged again until it has worked)", name)
            if fallback is not None:
                outer, self._inside = self._inside, ""  # (the name has it already)
                try:
                    self.run_step(simple, fallback)
                finally:
                    self._inside = outer
            return False
        if self._failed_steps:
            # it works again, so its simple way was not needed: whatever fails there next time is a new failure
            self._failed_steps = frozenset(failed for failed in self._failed_steps if failed != name and not failed.startswith(simple))
        return True

    def _run_inside(self, name: str, step: Callable) -> None:
        outer, self._inside = self._inside, f"{name}: "
        try:
            step()
        finally:
            self._inside = outer

    def fail_safe_over(self) -> None:
        """A plan worked: a step that fails in the next fail-safe is a new failure."""
        self._failed_steps = frozenset(name for name in self._failed_steps if not name.startswith(FAIL_SAFE))

    def publish_charger_mode(self) -> None:
        """The mode of the action, from the last plan and what is published now; after everything that can change the action.

        "error" is only for a failed plan whose car charges: the blueprints start the charger when the mode becomes "error",
        whatever the action says. They notify then too, so a planner that keeps failing shows it until something else has stopped
        the car, and not again at every swing of the load balancing: the action starts and stops the charger. ``plan_failed`` says
        all the time whether the plan failed. It is not in the decision the blueprints act on."""
        charging = self.charger_action == "charge" and self._charger_hold is None
        if self.charger_mode != "error":
            self._error_mode = None
        elif self._error_mode is None and charging:
            self._error_mode = True
        elif self._error_mode and not charging:
            self._error_mode = False
        for key, value in (("mode", "error" if self._error_mode else "normal"), ("plan_failed", self.plan_failed)):
            if self.own_attr("charger_action", key, None) != value:
                self.set_attr("charger_action", key, value)

    def report_conditions(self) -> None:
        """What is wrong by what the engine knows, for the problem sensor (JobResult.conditions). Only read: nothing is decided by it.

        The level of a car that is away or not plugged in is no problem: many cars only tell it at home or while they drive, and nothing
        is charged by it then."""
        if self._out is None:
            return
        conditions: dict[str, bool | None] = {}
        provider = self.price_provider
        if provider is not None and provider.prices_loaded():
            offline = self.grid_price_cache.get("using_offline_prices") is True
            conditions["prices_missing"] = offline
            # (one problem, not two, when none of the prices can be read; without solar panels nothing is sold)
            conditions["sell_prices_missing"] = (
                not offline and self.is_solar_configured() and provider.sell_sensor_chosen() and self.sell_price_cache.get("using_offline_prices") is True
            )
        if self.is_ev_configured():
            entity_id = self.config["ev_car"]["entity_ids"]["usable_battery_level_entity_id"]
            if self._snap is not None and entity_id in self._snap.states:  # (one that is not there at all is a repair of its own)
                conditions["battery_level_lost"] = self.battery_level(real=True, unknown=None) is None and self.is_ev_home() and not self._seen_unplugged()
        self._out.conditions = conditions

    def _seen_unplugged(self) -> bool:
        """Whether it is known that the car is not plugged in. What does not tell is no unplug."""
        if self.charger_plugged is False or self.charge_left or self._snap.charger_away or self.charger_guest():
            return True
        return self.charge_cable_in is False and not self.is_entity_configured(self.config["charger"]["entity_ids"]["status_entity_id"])

    def fail_safe_kwh_limit_reached(self) -> bool:
        """Whether the kWh per charge limit is known to be reached. When it cannot be told it is not known: the car is charged."""
        reached = []
        self.run_step(f"{FAIL_SAFE}the kWh per charge limit", lambda: reached.append(self.kwh_per_charge_reached()))
        return bool(reached and reached[0])

    def fail_safe_charge(self) -> list[str]:
        """Charge at max, or with what the load balancing has for the car. Returns the steps that failed."""
        most = self._max_amps
        steps = (
            ("the car's charge limit", lambda: self.publish_charging_limit(self.verify_charge_limit(self.get_max_recommended_charge_limit_battery_level())), None),
            ("the action charge", self.start_charging, lambda: self.publish_action_simply("charge")),
            ("the charging history", lambda: self.charging_history({"Price": 0.0, "Cost": 0.0, "kWh": 0.0, "battery_level": 0.0, "error": True}, "error"), None),
            ("the current", lambda: self.set_charger_phase_limits(most(), most()), lambda: self.publish_current_simply(most(), most())),
            ("the charging rule", self._fail_safe_rule, None),  # (last: it says what the car was given)
        )
        return [name for name, step, fallback in steps if not self.run_step(FAIL_SAFE + name, step, fallback)]

    def _fail_safe_result(self) -> str:
        """What the car was given: "max", "limited" by the load balancing, or "stopped" by it."""
        if not self.site_active():
            return "max"
        if self.charger_action != "charge" or sum(self.current_charging_amps) <= 0:
            return "stopped"
        return "max" if self.current_charging_amps == _whole(self._max_amps()) else "limited"

    def _fail_safe_rule(self, fresh: bool = True) -> None:
        key = {"max": "error_charging_max", "limited": "error_charging_limited", "stopped": "error_no_current"}[self._fail_safe_result()]
        self._fail_safe_rule_set = f"{emoji_parse({'error': True})}{self.t(f'ui.charge_if_needed.{key}')}"
        self.set_charging_rule(self._fail_safe_rule_set, fresh=fresh)

    def fail_safe_rule_again(self) -> None:
        """The load balancing changed the current between two plans: the rule of the failed plan says what the car has now."""
        if self.charger_mode == "error" and self._fail_safe_rule_set and self.last_charging_rule_text == self._fail_safe_rule_set:
            self.run_step("the rule of the failed plan", lambda: self._fail_safe_rule(fresh=False))

    def fail_safe_stop(self) -> list[str]:
        """The kWh per charge limit is reached: the charger stays stopped, at 0 A. Returns the steps that failed."""
        none = [0, 0, 0]
        steps = (
            ("the action stop", self.stop_charging, lambda: self.publish_action_simply("stop")),
            ("the charging rule", lambda: self.set_charging_rule(self.kwh_per_charge_rule()), None),
            (
                "the current", lambda: self.set_charger_phase_limits(self._stop_circuit_amps(), none),
                lambda: self.publish_current_simply(self.current_circuit_amps, none),
            ),
            # closes the session, stops a charger that goes on
            ("the stop at the kWh per charge limit", lambda: self.set_charging_rule(self._kwh_limit_stop()), None),
        )
        return [name for name, step, fallback in steps if not self.run_step(FAIL_SAFE + name, step, fallback)]

    def fail_safe_text(self) -> str:
        """What the car was given, for the notification of the failed plan."""
        result = self._fail_safe_result()
        if result == "max":
            return "setting charger and car to max"
        if result == "limited":
            amps = self.current_charging_amps
            return f"charging with the {max(amps)} A on {sum(1 for value in amps if value > 0)} phase(s) the load balancing has for the car"
        if self.site_live_amps() is None:
            return "this car's share of the grid connection is not known, so the charger is stopped until it is"
        return "the load balancing has no current for the car, so the charger is stopped until it has"

    # the simple way: only what is published, written straight

    def publish_action_simply(self, action: str) -> None:
        if self._charger_hold is None:  # (the test of the automation holds its own action)
            if action == "charge":
                self.charger_enabled = True
            elif self.charger_action != action:
                self.charger_stopped_at = self.now()
            self.charger_action = action
        self._write_action_simply()

    def _write_action_simply(self) -> None:
        hold = self._charger_hold
        held = None if hold is None else "stop" if hold.get("site_stop") else hold["kind"]
        self.set_state("charger_action", held or self.charger_action)
        self.set_attr("charger_action", "charger_enabled", True if held else self.charger_enabled)
        self.set_attr("charger_action", "stop_request", self.charger_stop_request)

    def publish_current_simply(self, circuit_amps: list, charger_amps: list) -> None:
        """set_charger_phase_limits without what is not the current itself: never above it, and never above the load balancing."""
        hold = self._charger_hold
        if hold is not None:
            # as there: the test's amps, and a held stop leaves the circuit open
            charger_amps = hold["amps"]
            circuit_amps = charger_amps if sum(charger_amps) > 0 else self._max_amps()
        wanted, circuit = _whole(charger_amps), _whole(circuit_amps)
        amps = wanted
        if self.site_active():
            self.requested_circuit_amps, self.requested_charger_amps = list(circuit), list(wanted)
            amps = self.site_amps_simply(wanted)
            if amps != wanted:
                circuit = list(amps)
        self._write_current(circuit, amps, stopped=sum(wanted) > 0 and sum(amps) <= 0)
        if self.site_active():
            self.run_step("the text of the load balancing", lambda: self._site_text_simply(wanted, amps))

    def _write_current(self, circuit: list[int], amps: list[int], stopped: bool) -> None:
        # the current first: whatever fails below, it stands
        self.current_circuit_amps, self.current_charging_amps, self.full_current_since = circuit, amps, None
        for i in range(3):
            self.set_state(f"charger_phase_{i + 1}_amps", amps[i])
            self.set_attr("charger_action", f"phase_{i + 1}_amps", amps[i])
            self.set_attr("charger_action", f"circuit_phase_{i + 1}_amps", circuit[i])
        if self._charger_hold is not None:
            self._charger_hold["site_stop"] = stopped
            self._write_action_simply()
        elif stopped:
            self.publish_action_simply("stop")  # (a blueprint starts the charger on "charge" also with 0 A)
        self.set_state("charging_watts", sum(amps) * self.config["charger"]["power_voltage"])

    def tell_site(self) -> None:
        """publish_site, also when a part of it fails. A current the load balancing cannot be told is not published: it counts with
        what it was told last, so the car gets no more than that."""
        if self.run_step("telling the load balancing", self.publish_site, self.publish_site_simply):
            return
        if not self.site_active() or self._out is None or self._out.site is not None:
            return
        amps = [min(int(amps), told) for amps, told in zip(self.current_charging_amps, self._site_told)]
        if amps != self.current_charging_amps:
            self._write_current(list(amps), amps, stopped=sum(amps) <= 0 and self.charger_action == "charge")

    def _site_text_simply(self, wanted: list, amps: list) -> None:
        self.set_attr("charger_action", "site_limited", amps != wanted)
        self.set_attr("charger_action", "site_available", _whole(self.site_live_amps() or [0, 0, 0]))
        self.site_charging_text = self.site_text(wanted, amps)
        if self.last_charging_rule_text:
            self.set_charging_rule(self.last_charging_rule_text, fresh=False)

    def site_live_amps(self) -> list[float] | None:
        """The amps per phase the load balancing has for this car now, None when they cannot be read."""
        live = self._site().get("live")
        if not isinstance(live, (list, tuple)) or len(live) < 3:
            return None
        amps = [float_or_none(value) for value in live[:3]]
        return amps if all(value is not None and math.isfinite(value) for value in amps) else None

    def site_amps_simply(self, wanted: list) -> list[int]:
        """site_clamp, and when that fails too the plain arithmetic of it: never more on a phase than the load balancing has or than
        is asked for, and never more power than site_clamp gives. No current when it cannot be told. Never raises."""
        given = [0, 0, 0]

        def usual() -> None:
            given[:] = _whole(self.site_clamp(wanted))

        def plain() -> None:
            given[:] = self._site_amps_plain(wanted, live)

        live = self.site_live_amps()
        if live is not None and sum(wanted) > 0:
            self.run_step("the share of the load balancing", usual, plain)
        return given

    def _site_amps_plain(self, wanted: list, live: list[float]) -> list[int]:
        solar = self.config["solar"]
        phases = int(self.config["charger"]["charging_phases"])
        single_min, single_max = int(solar["charging_single_phase_min_amp"]), int(solar["charging_single_phase_max_amp"])
        # a shared circuit decides the phases of its chargers (not of a charger with one phase)
        only = self._site().get("circuit_phases") if phases > 1 else None
        if sum(1 for value in wanted if value > 0) == phases and only in (None, 0, phases):
            amps = min(max(wanted), *(int(value) for value in live[:phases]))
            # (all phases only where they give more than 1 phase can, like the steps of charging_power_dict)
            if amps >= max(int(solar["charging_three_phase_min_amp"]), 1) and amps * phases > single_max:
                return _whole([amps] * phases)
        if only in (None, 0, 1):
            amps = min(max(wanted), single_max, int(live[0]))
            if amps >= max(single_min, 1):
                return [amps, 0, 0]
        return [0, 0, 0]
