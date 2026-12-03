"""Smart charging: to the max recommended level in the cheapest priced hours before the next departure."""
from __future__ import annotations

import datetime
import logging

from ....const import SMART_DEFAULT_DEPARTURE_TIME
from ....prices.intervals import price_interval_at
from ....utils.helpers import days_between, in_between
from ..charge_plan import FUNC_NAME

_LOGGER = logging.getLogger(__name__)

# below this the battery is taken to be full (a cold battery may stop at 99%: no tiny rest is asked for)
SMART_MIN_KWH = 0.01


def smart_deadline(
    day: datetime.date, work_goto: datetime.datetime | None = None, trip_goto: datetime.datetime | None = None, after: datetime.datetime | None = None
) -> datetime.datetime | None:
    """The departure Smart charges to for `day`: on a work day the work plan's departure, on a day without work 07:00; a trip
    departure of the day counts too, the earliest of them. With `after` (now) only the ones still ahead count, None when none
    is: the next day's is then the next departure. The times are local clock times of the plan (naive, like the plan's hours):
    07:00 is the same wall-clock time on a day the clock changes, as the hours of the plan are. The buffer before the departure
    ('Hours before departure') is applied by the caller, to every one of them."""
    candidates = [work_goto if isinstance(work_goto, datetime.datetime) else datetime.datetime.combine(day, SMART_DEFAULT_DEPARTURE_TIME)]
    if isinstance(trip_goto, datetime.datetime):
        candidates.append(trip_goto)
    candidates = [departure.replace(tzinfo=None) for departure in candidates]
    if after is not None:
        candidates = [departure for departure in candidates if departure > after]
    return min(candidates) if candidates else None


class FutureSmart:
    """The Smart charging method."""

    def smart_departure(self, ctx, day) -> datetime.datetime | None:
        """The departure of the plan's `day` that Smart charges to, None when it has passed (the car is gone, or the plan's day
        starts after it). Smart tells nothing about a departure: the 07:00 is a time to be ready by, not a departure the user set,
        so a car plugged in when there is no longer time to charge before it with the buffer (06:10 with 2 hours) is planned for
        the next departure instead of charging at once, in the morning's dear hours. A car that was plugged in before keeps
        07:00: what is missing is charged in the hours inside the buffer."""
        plan_day = ctx.charging_plan[day]
        date = plan_day['start_of_day'].date()
        work_goto = plan_day['work_goto'] if plan_day['workday'] else None
        trip_goto = plan_day['trip_goto'] if plan_day['trip'] else None
        departure = smart_deadline(date, work_goto, trip_goto, after=ctx.now)
        seven = datetime.datetime.combine(date, SMART_DEFAULT_DEPARTURE_TIME)
        own_seven = departure == seven and work_goto is None and (trip_goto is None or trip_goto.replace(tzinfo=None) != seven)
        buffer_begins = seven - datetime.timedelta(hours=self.departure_buffer_hours())
        if own_seven and ctx.now.replace(tzinfo=None) >= buffer_begins and self.plugged_in_since(buffer_begins):
            return smart_deadline(date, work_goto, trip_goto, after=seven)  # a later trip of the day, else none
        return departure

    def smart_level_at_departure(self, ctx, day, departure) -> float:
        """The battery level the plan has for the car at the departure of `day`, from the charging booked so far (and before the
        day's drive: the day's work and typical distance are taken off after it)."""
        plan_day = ctx.charging_plan[day]
        if plan_day['workday'] and departure <= plan_day['work_goto']:
            return sum(plan_day['battery_level_before_work'])
        return sum(plan_day['battery_level_after_work'])

    def smart_planner(self, ctx, day):
        """Fill the battery to the max recommended level before the departure of `day`, in the cheapest hours between the
        departure before it (or now) and this one. Prices are the plan's own (published, then the price provider's forecast,
        then the price database): an hour with no price is never planned. Nothing is booked in the hours the car is at work
        or away, and no notification is made for a departure Smart chose itself."""
        if not self.smart_charging_enabled():
            return
        try:
            departure = self.smart_departure(ctx, day)
            if departure is None:
                return
            window_start = ctx.smart_window_start or ctx.current_hour
            ctx.smart_window_start = departure
            plan_day = ctx.charging_plan[day]
            last_charging = self.last_charging_hour(departure)

            trip_battery_level_needed = plan_day['trip_battery_level_needed'] + plan_day['trip_battery_level_above_max'] if plan_day['trip'] else 0.0
            target_level = min(max(self.get_max_recommended_charge_limit_battery_level(), trip_battery_level_needed), 100.0)
            kwh_needed = self.kwh_needed_for_charging(target_level, self.smart_level_at_departure(ctx, day, departure))
            if kwh_needed <= SMART_MIN_KWH:
                return

            for timestamp, price in ctx.sorted_by_cheapest_price:
                if kwh_needed <= SMART_MIN_KWH:
                    break
                if not in_between(timestamp, window_start, last_charging + datetime.timedelta(hours=1)):
                    continue

                price_interval = price_interval_at(ctx.grid_prices, timestamp)
                timestamp = self.change_timestamp_with_minutes(ctx.charging_plan, timestamp)
                if price_interval is not None and timestamp >= price_interval[1]:
                    continue

                hour_in_chargeHours, kwh_available = self.kwh_available_in_hour(ctx.chargeHours, timestamp)
                if hour_in_chargeHours and not kwh_available:
                    continue

                what_day = days_between(self.now(), timestamp)
                if what_day < 0:
                    continue

                # nothing while the car is at work or on a trip, planned or remembered. The planned trip's own hours before its
                # departure are not away: a car still plugged in after it charges until the moved departure
                _, on_trip = self.available_for_charging_prediction(ctx.charging_plan, timestamp, ctx.trip_date_time, ctx.trip_homecoming_date_time)
                own_trip = plan_day['trip'] and timestamp < plan_day['trip_goto']
                if self.car_at_work(ctx.charging_plan, timestamp) or self.away_on_remembered_trip(timestamp) or (on_trip and not own_trip):
                    continue

                battery_level_id, max_recommended_charge_limit_battery_level = self.what_battery_level(ctx, what_day, timestamp, price, day)
                if not battery_level_id:
                    continue

                kwh_before = ctx.totalkWh
                kwh_needed, ctx.totalCost, ctx.totalkWh, battery_level_added, cost_added = self.add_to_charge_hours(
                    ctx.chargeHours, ctx.charging_plan, kwh_needed, ctx.totalCost, ctx.totalkWh, timestamp, price, None, None, kwh_available,
                    sum(ctx.charging_plan[what_day][battery_level_id]),
                    check_max_charging_plan={"day": day, "what_day": what_day, "battery_level_id": battery_level_id},
                    max_recommended_battery_level=max_recommended_charge_limit_battery_level, rules=["smart"], until=departure,
                )
                if timestamp in ctx.chargeHours and battery_level_added:
                    self.remove_solar_prediction_from_charge_hours(ctx.charging_plan, ctx.energy_prediction_db, timestamp, day, battery_level_added)
                    charging_sessions_id = self.add_charging_session_to_day(ctx, timestamp, what_day, battery_level_id)
                    self.add_charging_to_days(ctx, day, what_day, charging_sessions_id, battery_level_added)
                    if plan_day['offday']:
                        plan_day['offday_total_cost'] += cost_added
                        plan_day['offday_total_kwh'] += ctx.totalkWh - kwh_before
        except Exception as e:
            error_message = f"Error in smart charging for day {day}: {e} {type(e)}"
            _LOGGER.warning(error_message)
            self.persistent_notification(error_message, f"{self.title} error", notification_id=f"{self.name}_{FUNC_NAME}_{ctx.sub_func_name}_smart_error")
