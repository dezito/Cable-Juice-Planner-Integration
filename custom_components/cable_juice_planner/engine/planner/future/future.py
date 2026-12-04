"""The future charging plan: all rules that add charge hours."""
from __future__ import annotations

import datetime
import logging

from ....utils.helpers import days_between, end_of_day, reset_datetime
from .context import FutureContext
from .departure import FutureDeparture
from .scheduled import FutureScheduled
from .smart import FutureSmart
from .solar import FutureSolar
from .support import FutureSupport
from .unscheduled import FutureUnscheduled

_LOGGER = logging.getLogger(__name__)


class FutureCharging(FutureSupport, FutureScheduled, FutureSmart, FutureUnscheduled, FutureDeparture, FutureSolar):
    """The future charging plan: all rules that add charge hours."""

    def future_charging(self, battery_expenses, chargeHours, charging_plan, cheap_average_price, current_hour, fill_up_price_limits, grid_prices, now, solar_over_production, sorted_by_cheapest_price, trip_date_time, trip_homecoming_date_time, trip_range, work_overview, totalCost, totalkWh):
        ctx = FutureContext(
            battery_expenses=battery_expenses,
            chargeHours=chargeHours,
            charging_plan=charging_plan,
            cheap_average_price=cheap_average_price,
            current_hour=current_hour,
            fill_up_price_limits=fill_up_price_limits,
            grid_prices=grid_prices,
            now=now,
            solar_over_production=solar_over_production,
            sorted_by_cheapest_price=sorted_by_cheapest_price,
            trip_date_time=trip_date_time,
            trip_homecoming_date_time=trip_homecoming_date_time,
            trip_range=trip_range,
            work_overview=work_overview,
            totalCost=totalCost,
            totalkWh=totalkWh,
        )

        ctx.sub_func_name = "future_charging"

        ctx.unused_solar_kwh = {}
        ctx.unused_solar_cost = {}
        ctx.solar_unit = self.get_solar_sell_price()

        ctx.ignored_reference_battery_level = 0.0
        ctx.very_cheap_max_battery_level = self.get_very_cheap_grid_charging_max_battery_level()
        ctx.ultra_cheap_max_battery_level = self.get_ultra_cheap_grid_charging_max_battery_level()

        ctx.days_need_between_recommended_full_charge = self.number_state("full_charge_recommended", error_state=0.0)
        last_full_charge = self.sensor_states.get("last_full_charge")
        ctx.days_since_last_fully_charged = days_between(last_full_charge if isinstance(last_full_charge, datetime.datetime) else reset_datetime(), self.now())
        ctx.charger_status = self.get_state(self.config['charger']['entity_ids']['status_entity_id'], error_state="unavailable")

        for day in sorted([key for key in charging_plan.keys() if isinstance(key, int)]):
            ctx.day_before = max(day - 1, 0)
            ctx.day_after = min(day + 1, 7)
            ctx.last_charging = end_of_day(self.time_plus_days(day))

            starting_battery_level = min(sum(charging_plan[ctx.day_before]['battery_level_at_midnight']), 100.0) if day > 0 else self.battery_level()

            if starting_battery_level < 0.0:
                correction_percentage = abs(starting_battery_level)
                starting_battery_level += correction_percentage
                if not self.is_shadow:  # a shadow plan (the comparison) does not repeat the live plan's log
                    # (a later day runs empty on a plan with days without work and nothing charging for them: not a warning)
                    (_LOGGER.warning if day == 0 else _LOGGER.debug)(f"Starting battery level under 0% ({round(correction_percentage * -1, 1)}%) adding {round(correction_percentage, 1)}%")
            charging_plan[day]['battery_level_before_work'].append(starting_battery_level)
            charging_plan[day]['battery_level_after_work'].append(starting_battery_level)
            # today starts lower when yesterday's night shift is still to drive home (an entry of its own: the level now
            # stays the first one)
            if day == 0 and (way_home := self.way_home_from_yesterday(charging_plan)[1]) > 0.0:
                charging_plan[day]['battery_level_before_work'].append(-way_home)
                charging_plan[day]['battery_level_after_work'].append(-way_home)

            trip_battery_needed = 0.0

            if charging_plan[day]['trip']:
                trip_battery_needed = charging_plan[day]['trip_battery_level_needed'] + charging_plan[day]['trip_battery_level_above_max']

                if charging_plan[day]['workday'] and charging_plan[day]['trip_goto'] >= charging_plan[day]['work_goto']:
                    reference_battery_level = sum(charging_plan[day]['battery_level_after_work']) - charging_plan[day]['work_battery_level_needed']
                else:
                    reference_battery_level = sum(charging_plan[day]['battery_level_before_work'])

            _LOGGER.debug(f"---------------------------------{day} {charging_plan[day]['day_text']} {charging_plan[day]['work_goto']} {day}---------------------------------")

            if charging_plan[day]['workday']:
                charging_plan[day]['battery_level_after_work'].append(charging_plan[day]['work_battery_level_needed'] * -1)

            charging_plan[day]['battery_level_at_midnight'].append(sum(charging_plan[day]['battery_level_after_work']))

            # a trip day's sun in two parts: what comes after the departure fills the room the drive makes, so it takes none
            # from the charge before it. It is put in the level after the drive
            sun_after = 0.0
            if charging_plan[day]['trip']:
                sun_after = sum(charging_plan[day]['solar_prediction']) * self.sun_share_after_departure(charging_plan[day])

            battery_level_at_midnight_with_solar = sum(charging_plan[day]['battery_level_at_midnight']) + sum(charging_plan[day]['solar_prediction']) - sun_after
            max_allowed_battery_level = max(self.get_max_recommended_charge_limit_battery_level(), trip_battery_needed)

            if battery_level_at_midnight_with_solar > max_allowed_battery_level:
                charging_plan[day]['solar_prediction_corrected'] = True
                correction_percentage = max_allowed_battery_level - battery_level_at_midnight_with_solar
                charging_plan[day]['solar_prediction'].append(correction_percentage)
                charging_plan[day]['solar_kwh_prediction'].append(self.percentage_to_kwh(correction_percentage, include_charging_loss=True))
                if not self.is_shadow:  # a shadow plan (the comparison) does not repeat the live plan's log
                    _LOGGER.warning(f"Battery level on day {day} at midnight {battery_level_at_midnight_with_solar}% is above max allowed {max_allowed_battery_level}%, correcting solar prediction with {correction_percentage}%")

            sun_before = sum(charging_plan[day]['solar_prediction']) - sun_after
            charging_plan[day]['battery_level_at_midnight'].append(sun_before)

            if charging_plan[day]['trip']:
                # the sun before the departure that the cap would keep the grid from filling anyway: the trip needs that much
                # less. Else the trip is bought from the grid and the sun comes on top (a trip does not depend on the forecast)
                over_the_cap = max(sun_before - (max_allowed_battery_level - trip_battery_needed), 0.0)
                charging_plan[day]['trip_kwh_needed'] = max(self.kwh_needed_for_charging(trip_battery_needed, reference_battery_level + over_the_cap), 0.0)
            trip_drive = 0.0
            if charging_plan[day]['trip']:
                trip_drive = max(trip_battery_needed - self.get_min_trip_battery_level(), 0.0)

            if not self.plan_disabled():  # (Always charge and Do not charge plan nothing: no rule is run, nothing is warned about)
                try:  # a task in ev.py: its exception was never read
                    self.scheduled_planner(ctx, day)
                except Exception:  # noqa: BLE001
                    pass

            if self.solar_charging_enabled():
                if day > 0:
                    ctx.unused_solar_kwh[self.time_plus_days(day).date()] = sum(charging_plan[ctx.day_before]['solar_kwh_prediction'])
                    ctx.unused_solar_cost[self.time_plus_days(day).date()] = sum(charging_plan[ctx.day_before]['solar_cost_prediction'])

            # the sun after the departure that the drive makes no room for: the other rules leave room for it (the trip's own
            # charge, booked above, does not)
            sun_over = max(sun_after - trip_drive, 0.0)
            charging_plan[day]['battery_level_at_midnight'].append(sun_over)

            self.smart_planner(ctx, day)

            if not self.plan_disabled():
                self.unscheduled_planner(ctx, day)

            # after the trip's drive the sun from the departure on fills up to the max level (a full car takes no more)
            if sun_after > 0.0:
                room = self.get_max_recommended_charge_limit_battery_level() - (sum(charging_plan[day]['battery_level_at_midnight']) - sun_over - trip_drive)
                taken = min(sun_after, max(room, 0.0))
                if taken < sun_after:
                    charging_plan[day]['solar_kwh_prediction'].append(self.percentage_to_kwh(taken - sun_after, include_charging_loss=True))
                    charging_plan[day]['solar_prediction_corrected'] = True
                    charging_plan[day]['solar_prediction'].append(taken - sun_after)
                    sun_after = taken

            self.departure_planner(ctx, day)
            self.solar_prediction_planner(ctx, day)

            if charging_plan[day]['trip']:
                charging_plan[day]['battery_level_at_midnight'].append(-trip_drive)
                charging_plan[day]['battery_level_at_midnight'].append(sun_after - sun_over)

            if charging_plan[day]['offday']:
                charging_plan[day]['battery_level_at_midnight'].append(charging_plan[day]['offday_battery_level_needed'] * -1)
                if self.smart_charging_enabled():
                    # also the level after the day's work (what the hours of the day are checked against), else the day after
                    # the charging up to max could not use the hours after the departure: the car looks full all day
                    charging_plan[day]['battery_level_after_work'].append(charging_plan[day]['offday_battery_level_needed'] * -1)
        return [ctx.totalCost, ctx.totalkWh]
