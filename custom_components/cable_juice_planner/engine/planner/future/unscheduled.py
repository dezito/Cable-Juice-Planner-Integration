"""Charging that is not tied to a departure."""
from __future__ import annotations

import datetime
import logging

from ....utils.helpers import days_between, in_between
from ....prices.intervals import price_interval_at
from ..charge_plan import FUNC_NAME

_LOGGER = logging.getLogger(__name__)


class FutureUnscheduled:
    """Cheap hours, fill up and the recommended full charge."""

    def typical_floor_until(self, ctx, day, day_until: datetime.datetime) -> datetime.datetime:
        """The last hour the typical daily distance (Foresighted AI charging) of `day` may be charged in. Today's may wait for
        the cheaper hours of the night when the car's level covers what is left of today's driving: it is then charged for
        tomorrow's, so up to when that starts (or to an earlier work or trip departure tomorrow). Only from when today's
        driving begins: before it (00:05) the coming night is already today's, and waiting would move the charge a day on, night
        after night."""
        today = ctx.charging_plan[0]
        if day != 0 or self.now() < self.day_drive_window(today, None)[0] or self.battery_level() < today['offday_battery_level_needed']:
            return day_until
        tomorrow = ctx.charging_plan[1]
        until = self.day_drive_window(tomorrow, self.now())[0] - datetime.timedelta(hours=1)
        for planned, departure in (('workday', 'work_goto'), ('trip', 'trip_goto')):
            if tomorrow[planned] and tomorrow[departure]:
                until = min(until, self.last_charging_hour(tomorrow[departure]))
        return max(day_until, until)

    def before_the_drive_first(self, ctx, day, candidates: list) -> list:
        """The order today's typical distance is booked in: before today's driving begins, with a level that does not cover it,
        the hours before the driving come first (each group by price), so a cheaper noon does not take the charge the morning's
        drive needs."""
        today = ctx.charging_plan[0]
        drive_start = self.day_drive_window(today, None)[0]
        if day != 0 or self.now() >= drive_start or self.battery_level() >= today['offday_battery_level_needed']:
            return candidates
        return sorted(candidates, key=lambda item: item[0] >= drive_start)

    def unscheduled_planner(self, ctx, day):

        try:
            need_recommended_full_charge = ctx.days_need_between_recommended_full_charge != 0 and ctx.days_since_last_fully_charged > ctx.days_need_between_recommended_full_charge and day == 1

            if need_recommended_full_charge:
                if not self.is_shadow:  # a shadow plan (the comparison) does not repeat the live plan's log
                    _LOGGER.info(f"Days since last fully charged: {ctx.days_since_last_fully_charged}. Need full charge: {need_recommended_full_charge}")
            fill_up = self.fill_up_charging_enabled()
            cheap_grid_charging = self.cheap_grid_charging_enabled()
            # Foresighted AI charging too charges a day without work for its typical daily distance (weekly charging does it
            # with its floor, Smart charges to the max before the next departure)
            typical_floor = bool(
                not fill_up and not self.smart_charging_enabled() and ctx.charging_plan[day]['offday'] and ctx.charging_plan[day]['offday_battery_level_needed'] > 0.0
            )

            if fill_up or typical_floor or need_recommended_full_charge or cheap_grid_charging:
                midnight_battery_level = sum(ctx.charging_plan[day]['battery_level_at_midnight'])

                # fill up: the floor (the day's driving + min daily level) in the cheapest hours,
                # the rest up to the max recommended level only in the cheap hours of the week
                fill_up_floor_kwh = 0.0
                fill_up_top_kwh = 0.0
                at_risk = 0.0
                if fill_up or typical_floor:
                    floor_level = ctx.charging_plan[day]['offday_battery_level_needed'] + self.get_min_daily_battery_level()
                    if ctx.charging_plan[day]['offday']:
                        at_risk = self.chosen_percent_at_risk(ctx, day, midnight_battery_level, floor_level)
                    fill_up_floor_kwh = self.kwh_needed_for_charging(floor_level, midnight_battery_level - at_risk)
                if fill_up:
                    fill_up_top_kwh = self.kwh_needed_for_charging(self.get_max_recommended_charge_limit_battery_level(), midnight_battery_level)

                full_charge_kwh = 0.0
                waiting_for_full_charge_at_99 = (
                    self.battery_level() >= 99.0
                    and isinstance(self.full_charge_99_since, datetime.datetime)
                )
                if need_recommended_full_charge and not waiting_for_full_charge_at_99:
                    # from the day's own level (after the earlier days' charging and driving)
                    full_charge_kwh = self.kwh_needed_for_charging(100.0, midnight_battery_level)
                    if not self.is_shadow:  # a shadow plan (the comparison) does not repeat the live plan's log
                        _LOGGER.info(f"Needed for full charge: {round(full_charge_kwh,1)}kWh")

                if cheap_grid_charging:
                    # after the scheduled planner, so its charging counts
                    very_cheap_kwh_needed_today = self.kwh_needed_for_charging(ctx.very_cheap_max_battery_level, midnight_battery_level)
                    ultra_cheap_kwh_needed_today = self.kwh_needed_for_charging(ctx.ultra_cheap_max_battery_level, midnight_battery_level)
                else:
                    very_cheap_kwh_needed_today = ultra_cheap_kwh_needed_today = 0.0

                def kwh_still_needed():
                    return max(fill_up_floor_kwh, fill_up_top_kwh, full_charge_kwh, very_cheap_kwh_needed_today, ultra_cheap_kwh_needed_today)

                day_until = ctx.last_charging + datetime.timedelta(hours=1)
                floor_until = self.typical_floor_until(ctx, day, day_until) if typical_floor else day_until
                # what the user's own hours of the next day will give is not bought before them (hour_rules.py); the driving and
                # the full charge are. But today's typical distance that waits for the night is tomorrow's: an hour chosen before
                # tomorrow's driving starts comes in time for it, if the hours after it can make up for it should it fail
                if floor_until > day_until:
                    fill_up_floor_kwh -= self.chosen_kwh_ahead(ctx, day, midnight_battery_level, floor_until, fill_up_floor_kwh)
                chosen_ahead = self.chosen_kwh_ahead(ctx, day, midnight_battery_level)
                fill_up_top_kwh -= chosen_ahead
                very_cheap_kwh_needed_today -= chosen_ahead
                ultra_cheap_kwh_needed_today -= chosen_ahead
                # nor what the hours chosen after the car leaves today give, which are booked after this. A day off needs its floor
                # before that, so they do not count for it (they do when the driving has started and the plan is made again)
                late_hours = self.chosen_hours_too_late(ctx.charging_plan[day])
                late_kwh = self._chosen_kwh(ctx, ctx.charging_plan[day], midnight_battery_level, late_hours)
                fill_up_top_kwh -= late_kwh
                very_cheap_kwh_needed_today -= late_kwh
                ultra_cheap_kwh_needed_today -= late_kwh
                if not ctx.charging_plan[day]['offday']:
                    fill_up_floor_kwh -= late_kwh

                if kwh_still_needed() > 0.0:
                    # (weekly charging too when hours are chosen after the driving starts, as they take over the filling up at night,
                    # or right before it, as they can give nothing)
                    drive_first = typical_floor or late_hours or at_risk > 0.0
                    candidates = self.before_the_drive_first(ctx, day, ctx.sorted_by_cheapest_price) if drive_first else ctx.sorted_by_cheapest_price
                    for timestamp, price in candidates:

                        if not in_between(timestamp, ctx.current_hour, floor_until):
                            continue
                        floor_only = timestamp > day_until  # past the day's own hours: nothing but the typical distance
                        if floor_only and fill_up_floor_kwh <= 0.01:
                            continue
                        if days_between(self.now(), timestamp) not in ctx.charging_plan:
                            continue  # the last day's window ends just after midnight, in a day the plan does not have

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

                        # nothing while the car is on a trip, planned or remembered. The planned trip's own hours before its
                        # departure are not away: a car still plugged in after it charges until the moved departure
                        _, on_trip = self.available_for_charging_prediction(ctx.charging_plan, timestamp, ctx.trip_date_time, ctx.trip_homecoming_date_time)
                        own_trip = ctx.charging_plan[day]['trip'] and timestamp < ctx.charging_plan[day]['trip_goto']
                        if self.car_at_work(ctx.charging_plan, timestamp) or self.away_on_remembered_trip(timestamp) or (on_trip and not own_trip):
                            continue

                        # the full charge may go above the max recommended level (else the hour is refused at it)
                        full_charge_hour = full_charge_kwh > 0.01
                        battery_level_id, max_recommended_charge_limit_battery_level = self.what_battery_level(ctx, what_day, timestamp, price, day, max_level=100.0 if full_charge_hour else None)

                        if not battery_level_id:
                            continue

                        if full_charge_hour:
                            if not self.is_ev_configured(): #Sets battery level to 0.0 at midnight
                                battery_level_id = "battery_level_at_midnight"

                                '''if battery_level_id not in charging_plan[what_day]:
                                    battery_level_id = "battery_level_after_work"

                                if battery_level_id not in charging_plan[what_day]:
                                    battery_level_id = "battery_level_before_work"'''

                        very_cheap_price, ultra_cheap_price = self.cheap_price_check(ctx.cheap_average_price, ctx.grid_prices, price)

                        # 0.01: a cold battery may stop at 99%, don't keep asking the car for a tiny rest
                        if kwh_still_needed() <= 0.01:
                            break

                        full_charge_allowed = full_charge_hour and (very_cheap_price or ultra_cheap_price or not ctx.charging_plan['workday_in_week'])
                        if full_charge_allowed:
                            max_recommended_charge_limit_battery_level = 100.0 #Ignore solar over production
                        else:
                            # the other rules stay below the max recommended level
                            max_recommended_charge_limit_battery_level = min(max_recommended_charge_limit_battery_level, self.get_max_recommended_charge_limit_battery_level())

                        if full_charge_allowed and not floor_only:
                            kwh_needed = full_charge_kwh
                            hour_rules = ["battery_health"]
                        elif fill_up_floor_kwh > 0.01:
                            kwh_needed = fill_up_floor_kwh
                            hour_rules = ["fill_up"] if fill_up else ["typical_distance"]
                        elif fill_up_top_kwh > 0.01 and self.fill_up_cheap_enough(ctx.fill_up_price_limits, ctx.grid_prices, timestamp, price):
                            kwh_needed = fill_up_top_kwh
                            hour_rules = ["fill_up"]
                        elif ultra_cheap_price and ultra_cheap_kwh_needed_today > 0.01:
                            kwh_needed = ultra_cheap_kwh_needed_today
                            hour_rules = []
                            max_recommended_charge_limit_battery_level = min(max_recommended_charge_limit_battery_level, ctx.ultra_cheap_max_battery_level)
                        elif very_cheap_price and very_cheap_kwh_needed_today > 0.01:
                            kwh_needed = very_cheap_kwh_needed_today
                            hour_rules = []
                            max_recommended_charge_limit_battery_level = min(max_recommended_charge_limit_battery_level, ctx.very_cheap_max_battery_level)
                        else:
                            continue

                        kwh_before = ctx.totalkWh
                        kwh_left, ctx.totalCost, ctx.totalkWh, battery_level_added, cost_added = self.add_to_charge_hours(ctx.chargeHours, ctx.charging_plan, kwh_needed, ctx.totalCost, ctx.totalkWh, timestamp, price, very_cheap_price, ultra_cheap_price, kwh_available, sum(ctx.charging_plan[what_day][battery_level_id]), check_max_charging_plan={"day": day, "what_day": what_day, "battery_level_id": battery_level_id}, max_recommended_battery_level=max_recommended_charge_limit_battery_level, rules=hour_rules)
                        # the charged kWh count for every target level
                        kwh_added = self.percentage_to_kwh(battery_level_added, include_charging_loss=True)
                        fill_up_floor_kwh -= kwh_added
                        fill_up_top_kwh -= kwh_added
                        full_charge_kwh -= kwh_added
                        very_cheap_kwh_needed_today -= kwh_added
                        ultra_cheap_kwh_needed_today -= kwh_added

                        if timestamp in ctx.chargeHours and battery_level_added:
                            charging_sessions_id = self.add_charging_session_to_day(ctx, timestamp, what_day, battery_level_id)
                            self.add_charging_to_days(ctx, day, what_day, charging_sessions_id, battery_level_added)
                            if ctx.charging_plan[day]['offday']:
                                ctx.charging_plan[day]['offday_total_cost'] += cost_added
                                ctx.charging_plan[day]['offday_total_kwh'] += ctx.totalkWh - kwh_before
        except Exception as e:
            error_message = f"Error in fill up or need recommended full charge for day {day}: {e} {type(e)}"
            _LOGGER.warning(error_message)

            self.persistent_notification(error_message, f"{self.title} error", notification_id=f"{self.name}_{FUNC_NAME}_{ctx.sub_func_name}_fill_up_or_need_recommended_full_charge_error")
            raise  # a plan with these hours missing is not a plan (see cheap_grid_charge_hours)
