"""Charging for the scheduled work and trip departures."""
from __future__ import annotations

import datetime
import logging

from ....utils.helpers import days_between, in_between, reset_time_to_hour
from ....prices.intervals import price_interval_at
from ..charge_plan import FUNC_NAME
from ...control.readiness import MIN_SHORTFALL_PERCENT

_LOGGER = logging.getLogger(__name__)


class FutureScheduled:
    """Scheduled charging before work and trips."""

    def battery_level_full_on_next_departure(self, ctx, what_day):
        sub_sub_func_name = "battery_level_full_on_next_departure"

        try:
            if what_day == 7:
                return False

            for day in range(what_day + 1,8):
                if ctx.charging_plan[day]['trip']:
                    return False

                if ctx.charging_plan[day]['workday']:
                    if round(sum(ctx.charging_plan[day]["battery_level_before_work"]),0) >= self.get_max_recommended_charge_limit_battery_level():
                        return True
                    break
        except Exception as e:
            _LOGGER.error(f"Error in battery_level_full_on_next_departure what_day:{what_day}: {e} {type(e)}")
            self.persistent_notification(
                f"Error in battery_level_full_on_next_departure what_day:{what_day}: {e} {type(e)}",
                title=f"{self.title} error",
                notification_id=f"{self.name}_{FUNC_NAME}_{ctx.sub_func_name}_{sub_sub_func_name}_error"
            )

        return False

    def scheduled_charging_added(self, ctx, day, what_day, timestamp, battery_level_id, battery_level_added, cost_added, kwh_bought):
        """Book an hour added by scheduled_planner: the cost and bought kWh of trip/work and the battery levels."""

        total_trip_battery_level_needed = ctx.charging_plan[day]['trip_battery_level_needed'] + ctx.charging_plan[day]['trip_battery_level_above_max']
        work_battery_level_needed = ctx.charging_plan[day]['work_battery_level_needed']
        if ctx.charging_plan[day]['workday']:
            daily_minimum = self.get_min_daily_battery_level()
            battery_level_limit = min(
                max(self.get_max_recommended_charge_limit_battery_level(), total_trip_battery_level_needed),
                100.0,
            )
            # Over capacity: the earlier departure gets the capacity first (work wins a tie),
            # the later one only what is left up to the limit, with the daily minimum reserved for work.
            if work_battery_level_needed + daily_minimum + total_trip_battery_level_needed > battery_level_limit:
                work_goto = ctx.charging_plan[day].get('work_goto')
                trip_goto = ctx.charging_plan[day].get('trip_goto')
                trip_first = bool(work_goto and trip_goto and trip_goto < work_goto)
                if trip_first:
                    total_trip_battery_level_needed = min(total_trip_battery_level_needed, battery_level_limit)
                    work_battery_level_needed = min(
                        work_battery_level_needed,
                        max(battery_level_limit - daily_minimum - total_trip_battery_level_needed, 0.0),
                    )
                else:
                    work_battery_level_needed = min(work_battery_level_needed, max(battery_level_limit - daily_minimum, 0.0))
                    total_trip_battery_level_needed = min(
                        total_trip_battery_level_needed,
                        max(battery_level_limit - daily_minimum - work_battery_level_needed, 0.0),
                    )

        battery_level_sum = total_trip_battery_level_needed + work_battery_level_needed

        if battery_level_sum > 0.0:
            if "trip" in ctx.charging_plan[day]['rules']:
                trip_share = total_trip_battery_level_needed / battery_level_sum
                ctx.charging_plan[day]['trip_total_cost'] += trip_share * cost_added
                ctx.charging_plan[day]['trip_total_kwh'] += trip_share * kwh_bought

            for rule in ctx.charging_plan[day].get('rules', []):
                if 'workday_preparation' in rule:
                    work_share = work_battery_level_needed / battery_level_sum
                    ctx.charging_plan[day]['work_total_cost'] += work_share * cost_added
                    ctx.charging_plan[day]['work_total_kwh'] += work_share * kwh_bought
                    break

        charging_sessions_id = self.add_charging_session_to_day(ctx, timestamp, what_day, battery_level_id)
        self.add_charging_to_days(ctx, day, what_day, charging_sessions_id, battery_level_added)

    def _work_day_on_a_trip(self, ctx, day, departure) -> bool:
        """A work day's departure while the car is away on a trip that left before it: nothing to charge, nothing to tell.
        (A trip that departs at the same time is the day's own departure too.)"""
        plan_day = ctx.charging_plan[day]
        if departure != plan_day.get('work_goto'):
            return False
        if self.away_on_remembered_trip(departure):
            return True
        if not ctx.trip_date_time or ctx.trip_date_time >= departure:
            return False
        return self.available_for_charging_prediction(ctx.charging_plan, departure, ctx.trip_date_time, ctx.trip_homecoming_date_time)[1]

    def scheduled_planner(self, ctx, day):
        sub_sub_func_name = "scheduled_planner"

        try:
            if ctx.charging_plan[day]['workday'] or ctx.charging_plan[day]['trip']:
                if ctx.charging_plan[day]['workday']:
                    # the planner's own answer for the AI lookup (engine/planner/lookup.py): is the car on a trip at this work
                    # departure? Worked out for every work day, not only one with a shortfall; it changes nothing planned
                    ctx.charging_plan[day]['work_on_trip'] = bool(self._work_day_on_a_trip(ctx, day, ctx.charging_plan[day]['work_goto']))
                    ctx.last_charging = ctx.charging_plan[day]['work_last_charging']
                    next_departure = ctx.charging_plan[day]['work_goto']

                if ctx.charging_plan[day]['trip']:
                    ctx.last_charging = min(ctx.charging_plan[day]['work_last_charging'], ctx.charging_plan[day]['trip_last_charging']) if ctx.charging_plan[day]['workday'] else ctx.charging_plan[day]['trip_last_charging']
                    next_departure = min(ctx.charging_plan[day]['work_goto'], ctx.charging_plan[day]['trip_goto']) if ctx.charging_plan[day]['workday'] else ctx.charging_plan[day]['trip_goto']

                work_battery_level_needed = min(
                    ctx.charging_plan[day]['work_battery_level_needed'] + self.get_min_daily_battery_level(),
                    100.0,
                )
                reference_battery_level = sum(ctx.charging_plan[day]['battery_level_before_work'])
                if ctx.charging_plan[day]['workday'] and not ctx.charging_plan[day]['trip']:
                    # as for a trip (over_the_cap in future.py): the sun before the departure that the max level leaves no room
                    # for beside the grid charge counts instead of it
                    top = self.get_max_recommended_charge_limit_battery_level()
                    sun = min(max(ctx.charging_plan[day].get('sun_before_departure', 0.0), 0.0), max(top - reference_battery_level, 0.0))
                    reference_battery_level += max(sun - max(top - work_battery_level_needed, 0.0), 0.0)
                kwh_needed_today = max(self.kwh_needed_for_charging(work_battery_level_needed, reference_battery_level), 0.0)
                ctx.charging_plan[day]['work_kwh_needed'] = kwh_needed_today
                trip_after_work = bool(
                    ctx.charging_plan[day]['workday'] and ctx.charging_plan[day]['trip']
                    and ctx.charging_plan[day]['trip_goto'] > ctx.charging_plan[day]['work_homecoming'] > ctx.charging_plan[day]['work_goto']
                )
                if trip_after_work:
                    # the trip's need counts from the level after the work day's drive, so a charge before work is in it
                    # too: two needs, never added. work_left must come before work, trip_left is all that is to be charged
                    work_left, trip_left = kwh_needed_today, ctx.charging_plan[day]['trip_kwh_needed']
                    kwh_needed_today = max(work_left, trip_left)
                else:
                    if ctx.charging_plan[day]['workday']:
                        kwh_needed_today += ctx.charging_plan[day]['trip_kwh_needed']
                    else:
                        # a trip on a day without work: the trip's level is the whole need. The daily minimum (what the work
                        # day above adds) is no second need on top of it: a car under it would be charged that much too much
                        kwh_needed_today = ctx.charging_plan[day]['trip_kwh_needed']
                    work_left, trip_left = 0.0, kwh_needed_today

                def after_work(timestamp):
                    return trip_after_work and timestamp >= reset_time_to_hour(ctx.charging_plan[day]['work_homecoming'])

                def departure_for(timestamp):
                    # a trip after the homecoming from work: the hours after the homecoming end at the trip, not at the earlier work departure
                    if after_work(timestamp):
                        return ctx.charging_plan[day]['trip_goto']
                    return next_departure

                def needed_in(timestamp, work_comes_first):
                    """What the period may take. work_comes_first: after the work day, leave out what the work day must still
                    get before it (it counts for the trip too). Not in the last pass: that goes by the clock, so what is
                    left for the work day when it reaches the hours after it can't be charged before work."""
                    if not after_work(timestamp):
                        return max(work_left, trip_left)
                    return trip_left - (max(work_left, 0.0) if work_comes_first else 0.0)

                def charged(timestamp, kwh):
                    nonlocal work_left, trip_left, kwh_needed_today
                    trip_left -= kwh
                    if trip_after_work and timestamp < ctx.charging_plan[day]['work_goto']:
                        work_left -= kwh
                    kwh_needed_today = max(work_left, trip_left, 0.0)

                #Workaround for cold weather
                if kwh_needed_today <= max((self.config['ev_car']['battery_size'] / 100), 0.3):
                    kwh_needed_today = work_left = trip_left = 0.0

                while_count = 0
                while_loop = True

                while while_loop and while_count < 2:
                    for timestamp, price in ctx.sorted_by_cheapest_price:
                        if ctx.charging_plan[day]['workday'] and ctx.charging_plan[day]['trip'] and while_count == 0:
                            #_LOGGER.info(f"DEBUG {timestamp} {price} {charging_plan[day]['work_homecoming']} < {charging_plan[day]['trip_last_charging']} {charging_plan[day]['work_homecoming'] < charging_plan[day]['trip_last_charging']} {sum(charging_plan[day]['battery_level_before_work'])} >= ({charging_plan[day]['work_battery_level_needed']} + {self.get_min_daily_battery_level()}) {sum(charging_plan[day]['battery_level_before_work']) >= (charging_plan[day]['work_battery_level_needed'] + self.get_min_daily_battery_level())}")

                            if (ctx.charging_plan[day]['work_homecoming'] < ctx.charging_plan[day]['trip_last_charging']
                                and sum(ctx.charging_plan[day]['battery_level_before_work']) >= (ctx.charging_plan[day]['work_battery_level_needed'] + self.get_min_trip_battery_level())):
                                ctx.last_charging = ctx.charging_plan[day]['trip_last_charging']
                                if not self.is_shadow:  # a shadow plan (the comparison) does not repeat the live plan's log
                                    _LOGGER.info(f"Enought battery level for work, planning for trip {sum(ctx.charging_plan[day]['battery_level_before_work'])} >= ({ctx.charging_plan[day]['work_battery_level_needed']} + {self.get_min_trip_battery_level()})")
                                break

                        price_interval = price_interval_at(ctx.grid_prices, timestamp)
                        timestamp = self.change_timestamp_with_minutes(ctx.charging_plan, timestamp)
                        if price_interval is not None and timestamp >= price_interval[1]:
                            continue

                        if not in_between(timestamp, ctx.current_hour, ctx.last_charging + datetime.timedelta(hours=1)):
                            continue

                        hour_in_chargeHours, kwh_available = self.kwh_available_in_hour(ctx.chargeHours, timestamp)
                        if hour_in_chargeHours and not kwh_available:
                            continue

                        what_day = days_between(self.now(), timestamp)
                        if what_day < 0:
                            continue

                        battery_level_id, max_recommended_charge_limit_battery_level = self.what_battery_level(ctx, what_day, timestamp, price, day)
                        if not battery_level_id:
                            _LOGGER.debug(f"battery_level_id not found for day ({what_day}) {timestamp} {price}. continue to next cheapest timestamp/price")
                            continue

                        if self.battery_level_full_on_next_departure(ctx, what_day):
                            _LOGGER.debug(f"Max battery level reached for day ({what_day}) before work {timestamp} {price}. continue to next cheapest timestamp/price")
                            continue

                        working, on_trip = self.available_for_charging_prediction(ctx.charging_plan, timestamp, ctx.trip_date_time, ctx.trip_homecoming_date_time)
                        if working or on_trip:
                            continue

                        #Code below temporary disabled, maybe not needed anymore
                        '''if len(chargeHours) > 1:
                            filteredDict = {k: v for k, v in chargeHours.items() if type(k) is datetime.datetime}
                            if len(filteredDict) > 1:
                                first_charging_session = sorted(filteredDict.keys())[0]
                                trip_battery_level_needed = charging_plan[day]['trip_battery_level_needed'] + charging_plan[day]['trip_battery_level_above_max']

                                try:
                                    if (chargeHours[first_charging_session]['trip'] and
                                    timestamp < first_charging_session and
                                    trip_battery_level_needed != 100):
                                        if what_day != 0 and not charging_plan[day]['workday']:
                                            continue
                                except:
                                    pass'''

                        if round(kwh_needed_today, 1) > 0.0 and self.kwh_to_percentage(kwh_needed_today, include_charging_loss = True) > 0.0:
                            '''if round(sum(charging_plan[what_day][battery_level_id]), 0) >= self.get_max_recommended_charge_limit_battery_level() - 1.0:
                                #Workaround for cold battery percentage: ex. 90% normal temp = 89% cold temp
                                continue'''

                            needed = needed_in(timestamp, work_comes_first=True)
                            if round(needed, 1) <= 0.0:
                                continue
                            kwh_before = ctx.totalkWh
                            left, ctx.totalCost, ctx.totalkWh, battery_level_added, cost_added = self.add_to_charge_hours(ctx.chargeHours, ctx.charging_plan, needed, ctx.totalCost, ctx.totalkWh, timestamp, price, None, None, kwh_available, sum(ctx.charging_plan[what_day][battery_level_id]), check_max_charging_plan={"day": day, "what_day": what_day, "battery_level_id": battery_level_id},                             max_recommended_battery_level=max_recommended_charge_limit_battery_level, rules=ctx.charging_plan[day]['rules'], until=departure_for(timestamp))
                            charged(timestamp, needed - left)

                            if timestamp in ctx.chargeHours and battery_level_added:
                                self.scheduled_charging_added(ctx, day, what_day, timestamp, battery_level_id, battery_level_added, cost_added, ctx.totalkWh - kwh_before)
                        else:
                            while_loop = False
                            break
                    while_count += 1

                if kwh_needed_today > 0.0 and self.kwh_to_percentage(kwh_needed_today, include_charging_loss = True) > 0.0:
                    if not self.is_shadow:  # a shadow plan (the comparison) does not repeat the live plan's log
                        _LOGGER.warning(f"Not enought charging planned for day {day} kwh_needed_today {kwh_needed_today}kWh, using all available hours until {next_departure} to fullfill needed kWh")
                    # whole hours up to the departure hour (a departure at 07:30 is not allowed to book :30 slots on top of the hours)
                    departure_hour = reset_time_to_hour(next_departure)
                    # a later trip after the homecoming from work: the buffer is only a buffer, so what is still missing is charged up to the trip
                    trip_window = None
                    if ctx.charging_plan[day]['workday'] and ctx.charging_plan[day]['trip'] and ctx.charging_plan[day]['trip_goto'] > ctx.charging_plan[day]['work_homecoming'] > ctx.charging_plan[day]['work_goto']:
                        trip_window = (reset_time_to_hour(ctx.charging_plan[day]['work_homecoming']), reset_time_to_hour(ctx.charging_plan[day]['trip_goto']))
                    # first without the quiet hours, then as few of them as it takes, the cheapest first (hour_rules.py). By price,
                    # so what the work day must have before it is kept out of the hours after it until the second round
                    passes = [(start, False, False) for start in sorted(ctx.grid_prices)]
                    if (hour_rules := self.hour_rules()).window is not None and hour_rules.when_needed:
                        quiet = self.quiet_hours_last([start for start in ctx.grid_prices if self.grid_blocked(start)], ctx.grid_prices)
                        passes += [(start, True, True) for start in quiet] + ([(start, True, False) for start in quiet] if trip_after_work else [])
                    for start, quiet_needed, work_comes_first in passes:
                        if quiet_needed and self.quiet_hour_not_worth_it(start, kwh_needed_today):
                            break
                        in_trip_window = trip_window is not None and trip_window[0] <= start < trip_window[1]
                        if start < ctx.current_hour or (start >= departure_hour and not in_trip_window):
                            continue
                        # booked from the homecoming when the car comes home in the period, as in the cheapest hours above
                        price_interval = price_interval_at(ctx.grid_prices, start)
                        timestamp = self.change_timestamp_with_minutes(ctx.charging_plan, start)
                        if price_interval is not None and timestamp >= price_interval[1]:
                            continue
                        # never while the car is away, also on an earlier day than the departure's. The planned trip's own hours
                        # before its departure are not away: a car still plugged in after it charges until the moved departure
                        _, on_trip = self.available_for_charging_prediction(ctx.charging_plan, timestamp, ctx.trip_date_time, ctx.trip_homecoming_date_time)
                        own_trip = ctx.charging_plan[day]['trip'] and timestamp < ctx.charging_plan[day]['trip_goto']
                        if self.car_at_work(ctx.charging_plan, timestamp) or (on_trip and not own_trip) or self.away_on_remembered_trip(timestamp):
                            continue
                        hour_in_chargeHours, kwh_available = self.kwh_available_in_hour(ctx.chargeHours, timestamp)
                        if hour_in_chargeHours and not kwh_available:
                            continue

                        what_day = days_between(self.now(), timestamp)
                        if what_day < 0:
                            continue

                        # the hour's own price (not the loop variable of the price search above, which is some other hour's price)
                        hour_price = ctx.grid_prices[start]

                        battery_level_id, max_recommended_charge_limit_battery_level = self.what_battery_level(ctx, what_day, timestamp, hour_price, day)
                        if not battery_level_id:
                            continue

                        needed = needed_in(timestamp, work_comes_first=work_comes_first)
                        if round(needed, 1) > 0.0 and self.kwh_to_percentage(needed, include_charging_loss = True) > 0.0:
                            '''if round(sum(charging_plan[what_day][battery_level_id]), 0) >= self.get_max_recommended_charge_limit_battery_level() - 1.0:
                                #Workaround for cold battery percentage: ex. 90% normal temp = 89% cold temp
                                continue'''
                            kwh_before = ctx.totalkWh
                            left, ctx.totalCost, ctx.totalkWh, battery_level_added, cost_added = self.add_to_charge_hours(ctx.chargeHours, ctx.charging_plan, needed, ctx.totalCost, ctx.totalkWh, timestamp, hour_price, None, None, kwh_available, sum(ctx.charging_plan[what_day][battery_level_id]), check_max_charging_plan={"day": day, "what_day": what_day, "battery_level_id": battery_level_id}, max_recommended_battery_level=max_recommended_charge_limit_battery_level, rules=ctx.charging_plan[day]['rules'], departure_needs_it=quiet_needed)
                            charged(timestamp, needed - left)

                            if timestamp in ctx.chargeHours and battery_level_added:
                                self.scheduled_charging_added(ctx, day, what_day, timestamp, battery_level_id, battery_level_added, cost_added, ctx.totalkWh - kwh_before)
                    if round(kwh_needed_today, 1) > 0.0 and self.kwh_to_percentage(kwh_needed_today, include_charging_loss = True) > 0.0:
                        if not self.is_shadow:  # a shadow plan (the comparison) does not repeat the live plan's log
                            _LOGGER.warning(f"Battery level above max recommended charge limit {self.get_max_recommended_charge_limit_battery_level()}%, could not fullfill needed kWh for day {day}, left kwh_needed_today {kwh_needed_today}kWh")
                        departure, missing = next_departure, kwh_needed_today
                        if trip_after_work:
                            # the work day first while its departure is still ahead (a notice for a passed one is never sent),
                            # else what is missing is the trip's
                            work_departure = ctx.charging_plan[day].get('work_departure') or ctx.charging_plan[day]['work_goto']
                            if work_departure > self.now() and self.kwh_to_percentage(max(work_left, 0.0), include_charging_loss=True) >= MIN_SHORTFALL_PERCENT:
                                missing = work_left
                            else:
                                departure, missing = ctx.charging_plan[day]['trip_goto'], trip_left
                        if not self._work_day_on_a_trip(ctx, day, departure):
                            self.record_departure_shortfall(ctx, day, departure, max(missing, 0.0))
                self.record_need_beyond_full(ctx.charging_plan[day], lambda departure: self._work_day_on_a_trip(ctx, day, departure))
        except Exception as e:
            _LOGGER.error(f"Error in scheduled_planner day:{day}: {e} {type(e)}")
            self.persistent_notification(
                f"Error in scheduled_planner day:{day}: {e} {type(e)}",
                title=f"{self.title} error",
                notification_id=f"{self.name}_{FUNC_NAME}_{ctx.sub_func_name}_{sub_sub_func_name}_error"
            )
            raise Exception(f"Error in scheduled_planner day:{day}: {e} {type(e)}")
