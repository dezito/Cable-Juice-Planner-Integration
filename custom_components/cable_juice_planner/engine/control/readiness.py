"""Push notifications before a departure: the car will not be ready, or it is not plugged in for the planned charging.

The planner records a shortfall on the plan day when even every hour up to the departure is not enough
(record_departure_shortfall, called by scheduled_planner). The cron reads the stored plan, so a notice also goes out
when the plan hash skips the calculation.

While the plan charges, the cron also checks what the car does, so a plan that looks fine but that the car does not follow
is reported while there is still time to act: the car's own charge limit is below the need (the automation did not set
it), the car stops charging below the need, or it charges so much slower than planned that even every hour up to the
departure is not enough. The planner is not changed by these checks.

Each departure gets each notice once: the sent notices are kept in the runtime state and survive a restart.
"""
from __future__ import annotations

import datetime
import logging
from collections.abc import Callable

from ...const import CHARGING_METHOD_ALWAYS, MIN_SHORTFALL_PERCENT
from ...utils.helpers import reset_time_to_hour
from ..planner.hour_rules import QUIET, SKIP
from .connection_kwh import kwh_per_charge_limit

_LOGGER = logging.getLogger(__name__)

# notified from this long before the departure: in time to act (from the day before a morning departure); the planner's
# shortfall also needs the prices of every hour up to the departure, so in practice from when tomorrow's prices are known
DEPARTURE_NOTICE_HOURS = 24
# the slow charging check: the charging power over this many minutes, and below this share of the planned power
SLOW_MINUTES = 15
SLOW_RATIO = 0.8
# the plug-in reminder: the planned charging for the departure starts within this many minutes (or has started)
PLUG_IN_NOTICE_MINUTES = 60
# below this charger power a plugged-in state that does not say why (OCPP Preparing, Zaptec connected_finished) is a car that is not charging
PLUGGED_UNKNOWN_IDLE_W = 500.0
REASON_HOURS = "hours"
REASON_LIMIT = "limit"
# the kWh per charge limit left the plan less than the departure needs (planner/kwh_limit.py)
REASON_KWH = "kwh_limit"
# hours before the departure are quiet, or left out by the user (planner/hour_rules.py: the same words as the rules)
REASON_QUIET = QUIET
REASON_CHOICE = SKIP
WORK = "work"
TRIP = "trip"


def _for_departure(hour: dict) -> bool:
    """A planned charge for a work day or a trip (not a cheap or solar top-up)."""
    return any(value is True and (key == "trip" or key.endswith("workday_preparation")) for key, value in hour.items())


class ControlReadiness:
    """Notify when the car will not be ready for the next departure, or when it needs to be plugged in."""

    # ------------------------------------------------------------------ #
    # planner side
    # ------------------------------------------------------------------ #

    def record_departure_shortfall(self, ctx, day: int, departure: datetime.datetime, kwh_missing: float) -> None:
        """scheduled_planner: every hour up to the departure is used and kWh are still missing."""
        if self.plan_disabled():  # Always charge and Do not charge: no plan, nothing to tell about a departure
            return
        plan_day = ctx.charging_plan[day]
        if departure is None:
            return
        work_needed, trip_needed, both, trip_after_work = self._departure_needs(plan_day)
        before_work = sum(plan_day["battery_level_before_work"])
        if trip_after_work and before_work >= work_needed - 0.5:
            # a trip after the homecoming from work: the work day is covered, what is missing is the trip's
            departure = plan_day["trip_goto"]
        kind, set_departure = self._departure_of(plan_day, departure)
        # every hour up to the departure must have a price: hours without one are not planned, so "too few hours" would be
        # missing prices, not a fact. The notice waits for the prices
        hour = reset_time_to_hour(ctx.current_hour)
        while hour < reset_time_to_hour(departure):
            if hour not in ctx.grid_prices:
                _LOGGER.info("Departure %s: short of charging, but the price of %s is not known: no notice yet", departure, hour)
                return
            hour += datetime.timedelta(hours=1)
        cap = self._plan_cap(plan_day)
        # the charge limit is the reason when the need itself is above it; otherwise the hours up to the departure ran out
        over = self._departure_need_as_it_is(plan_day, kind) - cap
        at_limit = over >= 0.5
        plan_day["departure_shortfall"] = {
            "departure": departure,
            "set_departure": set_departure,
            "kind": kind,
            "missing": round(self.kwh_to_percentage(kwh_missing, include_charging_loss=True), 1),
            "reason": REASON_LIMIT if at_limit else REASON_HOURS,
            "limit": round(cap),
            "over": max(round(over), 1) if at_limit else 0,
        }
        if not at_limit and (held_back := self.hours_held_back(ctx.charging_plan, ctx.current_hour, departure)) is not None:
            plan_day["departure_shortfall"]["reason"] = held_back
        if (kwh_limit := self.kwh_limit_holds_back(ctx.charging_plan, departure)) is not None:
            # more hours, or a higher charge limit, would not help
            plan_day["departure_shortfall"].update(reason=REASON_KWH, over=0, **kwh_limit)
        if self._site().get("house_unknown"):  # kept with the plan: the meter can report before the plan is made again
            plan_day["departure_shortfall"]["house_unknown"] = True

    def record_need_beyond_full(self, plan_day: dict, away: Callable[[datetime.datetime], bool]) -> None:
        """scheduled_planner: a departure that needs more than a full battery is told also when there are hours enough to
        fill it (a shortfall of the hours is kept: its notice says both). Each departure by its own need: work and a trip
        added together may be covered by charging in between. away(departure): the car is on a trip then."""
        if self.plan_disabled():  # Always charge and Do not charge: no plan, nothing to tell about a departure
            return
        shortfall = plan_day.get("departure_shortfall")
        # (a shortfall of hours planned without house data is not told, so it must not hide this one)
        if shortfall and shortfall["missing"] >= MIN_SHORTFALL_PERCENT and not shortfall.get("house_unknown"):
            return
        # by kind, not by time: work and a trip can depart at the same time
        departures = [
            (plan_day[goto], kind, plan_day.get(as_set) or plan_day[goto])
            for kind, planned, goto, as_set in ((WORK, "workday", "work_goto", "work_departure"), (TRIP, "trip", "trip_goto", "trip_departure"))
            if plan_day.get(planned) and plan_day.get(goto)
        ]
        for departure, kind, set_departure in sorted(departures, key=lambda item: item[0]):
            if set_departure <= self.now() or (kind == WORK and away(departure)):
                continue
            over = self._departure_need_alone(plan_day, kind) - 100.0
            if over >= MIN_SHORTFALL_PERCENT:
                plan_day["departure_shortfall"] = {
                    "departure": departure, "set_departure": set_departure, "kind": kind, "missing": 0.0,
                    "reason": REASON_LIMIT, "limit": 100, "over": round(over), "beyond_full": True,
                }
                return

    def _departure_need_alone(self, plan_day: dict, kind: str) -> float:
        """One departure's own need, not cut to what the battery holds."""
        if kind == WORK:
            return plan_day.get("work_battery_level_needed", 0.0) + self.get_min_daily_battery_level()
        return max(self._departure_needs(plan_day)[1], plan_day.get("trip_battery_level_uncapped", 0.0))

    def _departure_need_as_it_is(self, plan_day: dict, kind: str) -> float:
        """The level a departure needs, not cut to what the battery holds: work and a trip that is not after the homecoming
        share one charge, a trip after it is charged for in between."""
        min_daily = self.get_min_daily_battery_level()
        work = self._departure_need_alone(plan_day, WORK) if plan_day.get("workday") else 0.0
        trip = self._departure_need_alone(plan_day, TRIP) if plan_day.get("trip") else 0.0
        _, _, both, trip_after_work = self._departure_needs(plan_day)
        if trip_after_work:
            return work if kind == WORK else trip
        if both is not None:
            return max(work, trip, work + trip - min_daily)
        return max(work, trip)

    def _plan_cap(self, plan_day: dict) -> float:
        """The level the plan charges a plan day to at most: a trip may be charged above the max recommended charge limit
        (trip_battery_level_above_max)."""
        if plan_day.get("trip") and plan_day.get("trip_battery_level_above_max", 0.0) > 0.0:
            return 100.0
        return self.get_max_recommended_charge_limit_battery_level()

    def _virtual_level_not_entered(self, level: float) -> bool:
        """A car without its integration charges from the level 0 of an unplugged car: no level was entered, the level is
        only what was counted since (the anchor's base is 0 and the level is still the counted one)."""
        anchor = getattr(self, "virtual_charge_anchor", None)
        return isinstance(anchor, dict) and anchor.get("base", 0.0) <= 0.0 and abs(level - anchor.get("level", 0.0)) <= 0.5

    def _departure_needs(self, plan_day: dict) -> tuple[float, float, float | None, bool]:
        """The levels a plan day needs: (work, trip, both, trip after work). both: work and a trip that is not after the
        homecoming share one charge (None otherwise); a trip after the homecoming is charged for in between."""
        min_daily = self.get_min_daily_battery_level()
        workday, trip = bool(plan_day.get("workday")), bool(plan_day.get("trip"))
        work_needed = min(plan_day.get("work_battery_level_needed", 0.0) + min_daily, 100.0) if workday else 0.0
        trip_needed = plan_day.get("trip_battery_level_needed", 0.0) + plan_day.get("trip_battery_level_above_max", 0.0) if trip else 0.0
        trip_after_work = workday and trip and plan_day["trip_goto"] > plan_day["work_homecoming"] > plan_day["work_goto"]
        both = work_needed + trip_needed - min_daily if workday and trip and not trip_after_work else None
        return work_needed, trip_needed, both, trip_after_work

    def _needed_level(self, plan_day: dict, kind: str) -> float:
        """The level the departure needs (the charging checks)."""
        work_needed, trip_needed, both, _ = self._departure_needs(plan_day)
        if both is not None:
            return min(both, 100.0)
        return min(work_needed if kind == WORK else trip_needed, 100.0)

    @staticmethod
    def _departure_of(plan_day: dict, departure: datetime.datetime) -> tuple[str, datetime.datetime]:
        """Work or trip, and the departure as set: work_goto and trip_goto are moved later for a car still plugged in after it."""
        if plan_day.get("workday") and departure == plan_day.get("work_goto"):
            return WORK, plan_day.get("work_departure") or departure
        if plan_day.get("trip") and departure == plan_day.get("trip_goto"):
            return TRIP, plan_day.get("trip_departure") or departure
        return WORK if plan_day.get("workday") else TRIP, departure

    # ------------------------------------------------------------------ #
    # cron side
    # ------------------------------------------------------------------ #

    def notify_departure_readiness(self) -> None:
        """Every cron (charge_trigger): never lets a failure here stop the rest of the cron."""
        try:
            self._notify_departure_readiness()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Departure readiness notification failed")

    def _notify_departure_readiness(self) -> None:
        # Always charge and Do not charge: no plan, nothing to tell about a departure. Except what the kWh per charge limit
        # keeps Always charge from
        always_limited = self.charging_method() == CHARGING_METHOD_ALWAYS and self.kwh_per_charge_budget() is not None
        if self.plan_disabled() and not always_limited:
            return
        now = self.now()
        self._forget_departure_notices(now)
        if not self.config.get("notification", {}).get("departure_readiness", True):
            self._readiness_seen.clear()
            self._plug_in_seen.clear()
            return
        # the level the plan uses: an unknown level is planned as 0 %, and a car without its integration has the level 0
        # while unplugged, counted up from there while it charges when no level was entered. There is no real level to
        # judge from, and a notice would be wrong
        level = self.battery_level(unknown=None)
        if level is None or (not self.is_ev_configured() and (level <= 0.0 or self._virtual_level_not_entered(level))):
            self._readiness_seen.clear()
            self._plug_in_seen.clear()
            return
        plan = getattr(self, "charging_plan", None) or {}
        days = [plan[day] for day in sorted(key for key in plan if isinstance(key, int)) if isinstance(plan[day], dict)]
        horizon = now + datetime.timedelta(hours=DEPARTURE_NOTICE_HOURS)
        if always_limited:
            if (shortfall := self._always_kwh_shortfall(self._departures(now, days, horizon), level)) is not None:
                self._notify_not_ready(now, shortfall)
            return
        shortfalls = [
            shortfall for day in days
            if isinstance(shortfall := day.get("departure_shortfall"), dict)
            and now < shortfall["set_departure"] <= horizon
            and (shortfall["missing"] >= MIN_SHORTFALL_PERCENT or shortfall.get("beyond_full"))
        ]
        # load balancing knows nothing of the house, now or when the plan was made: the plan lacks data, not hours. More than
        # a full battery follows from the need alone and is still told
        unknown_now = self._site().get("house_unknown")
        shortfalls = [
            shortfall for shortfall in shortfalls
            if shortfall.get("beyond_full") or not (unknown_now or shortfall.get("house_unknown"))
        ]
        for shortfall in sorted(shortfalls, key=lambda shortfall: shortfall["set_departure"]):
            self._notify_not_ready(now, shortfall)
        departures = self._departures(now, days, horizon)
        self._notify_plug_in(now, departures)
        self._notify_while_charging(now, days, departures, level)
        self._notify_car_limit_at_plug_in(now, days, departures, level)

    def _always_kwh_shortfall(self, departures: list[tuple[dict, str, datetime.datetime]], level: float) -> dict | None:
        """Always charge has no plan to record a shortfall: what the kWh per charge limit leaves for the next departure, from the
        level now. Only up to what Always charge would charge to without it."""
        if not departures:
            return None
        plan_day, kind, departure = departures[0]
        need = min(self._needed_level(plan_day, kind), self._plan_cap(plan_day))
        left = self.kwh_per_charge_budget()
        missing = need - level - self.kwh_to_percentage(left, include_charging_loss=True)
        if missing < MIN_SHORTFALL_PERCENT:
            return None
        return {
            "set_departure": departure, "kind": kind, "missing": round(missing, 1), "reason": REASON_KWH,
            "limit_kwh": round(kwh_per_charge_limit(self.config), 2), "left_kwh": round(left, 2),
        }

    def _departures(self, now: datetime.datetime, days: list[dict], horizon: datetime.datetime) -> list[tuple[dict, str, datetime.datetime]]:
        """(plan day, kind, departure as set) of the departures after now and within the horizon, the first first."""
        found = []
        for plan_day in days:
            if plan_day.get("workday") and plan_day.get("work_goto"):
                found.append((plan_day, *self._departure_of(plan_day, plan_day["work_goto"])))
            if plan_day.get("trip") and plan_day.get("trip_goto"):
                found.append((plan_day, *self._departure_of(plan_day, plan_day["trip_goto"])))
        return sorted(
            (item for item in found if isinstance(item[2], datetime.datetime) and now < item[2] <= horizon),
            key=lambda item: item[2],
        )
