"""Load balancing between the cars of a site (shared grid connection).

Only active when a site config entry exists; the snapshot then carries ``site``:

* ``hour_capacity``: hour (naive local) -> amps available per *charger* phase for this
  car in that hour (fuse - forecast house consumption - reservations of the cars ahead)
* ``live``: amps available per charger phase right now
* ``urgent_hours``: a trip within this many hours puts the car first
* ``circuit_phases``: on a shared circuit, the phases the charging car ahead uses (the
  circuit limit switches all its chargers), None otherwise

The planner asks :meth:`hour_kwh_capacity` instead of using the charger maximum, so an
hour with less capacity is charged with fewer amps and the rest is planned in other
hours. :meth:`site_clamp` limits every amps decision to the live capacity (1 phase or
stop when not even the minimum is available). Without a site nothing changes.
"""
from __future__ import annotations

import datetime
import logging

from ..utils.helpers import hours_between, reset_datetime, reset_time_to_hour
from .soc_power import planning_power_average, planning_power_cap

_LOGGER = logging.getLogger(__name__)


class Site:
    """Mixed into CJPEngine."""

    def site_active(self) -> bool:
        return bool(self._snap is not None and self._snap.site)

    def _site(self) -> dict:
        return self._snap.site if self.site_active() else {}

    # ------------------------------------------------------------------ #
    # Capacity -> amps
    # ------------------------------------------------------------------ #

    def _site_amps(self, capacity, max_watt: float | None = None, only_phases: int | None = None) -> tuple[int, int]:
        """(amps, phases) for the most power within capacity (amps per charger phase).

        Uses the same watt -> amps/phases table as the solar charging (charging_power_dict),
        so it switches between 1 phase and all phases with the configured min/max amps.
        ``only_phases`` keeps it to that number of phases (a shared circuit).
        """
        capacity = [max(float(value), 0.0) for value in capacity] + [0.0] * 3
        power_dict = self.charging_power_dict()
        for watt in sorted(power_dict, reverse=True):
            entry = power_dict[watt]
            if max_watt is not None and watt > max_watt + 0.5:
                continue
            amps, phases = entry["amp"], int(entry["phase"])
            if only_phases and phases != only_phases:
                continue
            if amps > 0 and all(capacity[i] >= amps for i in range(phases)):
                return int(amps), phases
        return 0, int(self.config["charger"]["charging_phases"])

    def hour_site_amps(self, hour: datetime.datetime) -> tuple[int, int] | None:
        """(amps, phases) for a planned hour, None without a site (charger maximum)."""
        if not self.site_active():
            return None
        capacity = self._site().get("hour_capacity", {}).get(reset_time_to_hour(hour))
        if capacity is None:
            return None
        return self._site_amps(capacity)

    def hour_kwh_capacity(self, hour: datetime.datetime) -> float:
        """kWh the charger can charge in a full hour (the planner's max_kwh_charging)."""
        site = self.hour_site_amps(hour)
        if site is None:
            return self.max_kwh_charging
        amps, phases = site
        return amps * self.config["charger"]["power_voltage"] * phases / 1000

    def hour_charging_amps(self, hour: datetime.datetime):
        site = self.hour_site_amps(hour)
        return self.config["charger"]["charging_max_amp"] if site is None else site[0]

    def soc_power_learning_enabled(self) -> bool:
        return bool(self._snap is not None and self._snap.settings.get("learn_soc_charge_power", False))

    def planning_kw_capacity(self, hour: datetime.datetime, soc_start: float, soc_end: float, base_kw: float) -> float:
        if not self.soc_power_learning_enabled():
            return base_kw
        site = self.hour_site_amps(hour)
        phases = site[1] if site is not None else int(self.config["charger"]["charging_phases"])
        return self.soc_power_clamp()(self.soc_power_model, phases, soc_start, soc_end, base_kw)

    def soc_power_clamp(self):
        """How the learned limits apply to an interval: a virtual EV's as a time-weighted average over its levels."""
        return planning_power_cap if self.is_ev_configured() else planning_power_average

    # ------------------------------------------------------------------ #
    # Live limit
    # ------------------------------------------------------------------ #

    def site_clamp(self, amps: list) -> list:
        """Limit requested amps per charger phase to the live capacity of the site. A capacity that is not known (the load
        balancing failed) is none until it is: never the charger's maximum."""
        if not self.site_active() or sum(amps) <= 0:
            return list(amps)
        if (live := self.site_live_amps()) is None:
            return [0, 0, 0]
        # the most power within the live capacity, never more than requested
        requested_watt = sum(float(a) for a in amps) * self.config["charger"]["power_voltage"]
        # a car that only charges on one phase is not switched by the circuit
        only_phases = self._site().get("circuit_phases") if int(self.config["charger"]["charging_phases"]) > 1 else None
        allowed, phases = self._site_amps(live, max_watt=requested_watt, only_phases=only_phases)
        if allowed <= 0:
            return [0, 0, 0]
        return [allowed if i < phases else 0 for i in range(3)]

    def site_text(self, requested: list, limited: list) -> str:
        if not self.site_active() or [int(a) for a in requested] == [int(a) for a in limited]:
            return ""
        island = "island_" if self._site().get("islanded") else ""
        if sum(limited) <= 0:
            return self.t(f"ui.site.{island}waiting")
        phases = sum(1 for value in limited if value > 0)
        return self.t(f"ui.site.{island}limited", amps=int(max(limited)), phases=phases)

    # ------------------------------------------------------------------ #
    # What the site needs from this car
    # ------------------------------------------------------------------ #

    _site_urgent_failed: bool = False  # the last check failed (warned once, until a check works again)

    def site_urgent(self) -> bool:
        """Battery under the daily minimum or a trip soon: this car goes first.

        Only the order of the cars is decided here, never the fuse: a check that fails counts as not urgent (the car is not
        put first on unknown data), and says so once in the log until a check works again."""
        try:
            urgent = False
            if self.kwh_per_charge_reached():
                pass  # it charges no more on this connection: it goes ahead of nobody
            elif self.battery_level() < self.get_min_daily_battery_level():
                urgent = True
            elif self.is_trip_planned():
                trip = self.get_trip_date_time()
                urgent = trip != reset_datetime() and 0 <= hours_between(self.now(), trip) <= float(self._site().get("urgent_hours", 12))
            self._site_urgent_failed = False
            return urgent
        except Exception as err:  # noqa: BLE001
            if not self._site_urgent_failed:
                _LOGGER.warning("Could not tell whether the car is urgent for the grid connection (it counts as not urgent): %s %s", err, type(err))
            self._site_urgent_failed = True
            return False

    def site_reservation(self) -> dict:
        """hour -> amps per charger phase of the planned charging hours."""
        reservation = {}
        for hour, data in (self.charge_hours or {}).items():
            if not isinstance(hour, datetime.datetime) or not isinstance(data, dict) or float(data.get("kWh", 0.0)) <= 0.0:
                continue
            site = self.hour_site_amps(hour)
            if site is None:
                amps, phases = int(self.config["charger"]["charging_max_amp"]), int(self.config["charger"]["charging_phases"])
            else:
                amps, phases = site
            if amps > 0:
                reservation[reset_time_to_hour(hour)] = [amps if i < phases else 0 for i in range(3)]
        return reservation

    _site_reserved: dict = {}  # the last reservation that could be made (replaced, never changed in place)

    def _reserve_site(self) -> None:
        self._site_reserved = self.site_reservation()

    _site_told: tuple = (0, 0, 0)  # the request the site was given last

    def publish_site(self) -> None:
        if self.site_active() and self._out is not None:
            # a reservation that fails keeps the last one: none would read as room for the cars behind
            self.run_step("the reservation for the other cars", self._reserve_site)
            self.publish_site_simply()
            # (last: the site must know the request whatever happens here)
            self._out.site["urgent"] = not self._snap.charger_away and self.site_urgent()

    def publish_site_simply(self) -> None:
        """What the site must know: the request and the wish, with the last reservation."""
        if self.site_active() and self._out is not None:
            # a car away from a shared charger asks for nothing and goes ahead of nobody; its plan stays reserved (the site
            # counts the cars of one charger together)
            away = self._snap.charger_away
            told = {
                "reservation": dict(self._site_reserved),
                "request": [int(a) for a in self.current_charging_amps] if self.charger_action == "charge" and not away else [0, 0, 0],
                # what the plan asks for before the site's limit (BattMind keeps it free for a car ahead of the home battery). Not
                # by the action: a car the site stopped (no room for its minimum) still wants its current. Every plan sets it,
                # 0 when the plan itself stops; 0 away from a shared charger (the car on it wishes for it)
                "wish": [int(a) for a in self.requested_charger_amps] if not away else [0, 0, 0],
                "urgent": False,
            }
            self._out.site, self._site_told = told, tuple(told["request"])

    def site_limit(self) -> None:
        """Job: the site is overloaded or capacity changed, apply the live limit again."""
        # a test hold that ran out is put back first: the action and the requested amps read below are then the plan's,
        # not the test's (the restore applies the plan's amps itself)
        self.charger_hold_active()
        if self.charger_action == "charge":
            circuit_amps, charger_amps = self.requested_circuit_amps, self.requested_charger_amps
            self.run_step(
                "the load balancing's limit of the current",
                lambda: self.set_charger_phase_limits(circuit_amps, charger_amps),
                lambda: self.publish_current_simply(circuit_amps, charger_amps),  # an overload must not wait for the next plan
            )
        self.tell_site()
        self.fail_safe_rule_again()
        self.publish_charger_mode()
