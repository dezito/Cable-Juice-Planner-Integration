"""The charging plan (engine part): port of ev.py cheap_grid_charge_hours.

The function is kept as one method with the nested planners of the original, so the
order of the calculations (and the floating point results) stay the same. The
PyScript tasks inside are called sequentially; where the original never read a task
result, an exception is swallowed the same way.
"""
from __future__ import annotations

import datetime
import logging
from collections import defaultdict
from copy import deepcopy
from pprint import pformat

from ...const import CHARGING_ALLOWED_AFTER_GOTO_TIME
from ...utils.formatting import emoji_parse, emoji_text_format, join_unique_emojis
from ...utils.helpers import (
    average,
    check_next_24_hours_diff,
    date_to_string,
    day_of_week_text,
    days_between,
    in_between,
    minutes_between,
    reset_datetime,
    reset_time_to_hour,
    round_up,
)
from .blocks import PlannerBlocks
from .charge_plan import ChargePlan
from .comparison import PlannerComparison
from .lookup import publish_lookup, publish_lookup_failed, publish_lookup_unavailable
from .future import FutureCharging
from .hour_rules import PlannerHourRules
from .kwh_limit import PlannerKwhLimit
from .shadow import PlannerShadow

_LOGGER = logging.getLogger(__name__)
FUNC_NAME = "cheap_grid_charge_hours"


class Planner(ChargePlan, FutureCharging, PlannerShadow, PlannerComparison, PlannerKwhLimit, PlannerHourRules, PlannerBlocks):
    """The charging plan, the departure plan and the overview markdown."""

    def merge_charge_intervals(self, charge_hours):
        merged_intervals = []
        has_combined = False
        current_interval = None

        for timestamp, value in sorted(charge_hours):
            if current_interval is None:
                current_interval = {
                    "start": self.charge_plan_start(timestamp),
                    "end": self.charge_plan_end(timestamp, value['kWh']),
                    "type": emoji_parse(value),
                    "percentage": value['battery_level'],
                    "kWh": round(value['kWh'], 2),
                    "cost": None if value['Cost'] is None else round(value['Cost'], 2),
                    "unit": None if value['Price'] is None else round(value['Price'], 2),
                }
            elif timestamp == current_interval["end"] and days_between(current_interval["start"], timestamp) == 0:
                has_combined = True
                current_interval["end"] = self.charge_plan_end(timestamp, value['kWh'])
                current_interval["type"] = join_unique_emojis(current_interval["type"], emoji_parse(value))
                current_interval["percentage"] += value['battery_level']
                current_interval["kWh"] += round(value['kWh'], 2)
                if value['Cost'] is None or current_interval["cost"] is None:  # a price that is not known: neither is the sum
                    current_interval["cost"] = current_interval["unit"] = None
                else:
                    current_interval["cost"] += round(value['Cost'], 2)
                    if current_interval["kWh"] > 0.0:
                        current_interval["unit"] = current_interval["cost"] / current_interval["kWh"]
            else:
                merged_intervals.append(current_interval)
                current_interval = {
                    "start": self.charge_plan_start(timestamp),
                    "end": self.charge_plan_end(timestamp, value['kWh']),
                    "type": emoji_parse(value),
                    "percentage": value['battery_level'],
                    "kWh": round(value['kWh'], 2),
                    "cost": None if value['Cost'] is None else round(value['Cost'], 2),
                    "unit": None if value['Price'] is None else round(value['Price'], 2),
                }

        if current_interval:
            merged_intervals.append(current_interval)

        return merged_intervals, has_combined

    def cheap_grid_charge_hours(self, force_recalculate=False):
        """A plan that fails raises: charge_if_needed's error mode. Never a silent fall back on the old or a partial plan."""
        try:
            energy_prediction = self.prepare_charging_plan()
            if energy_prediction is None:
                # no plan this time: the AI tools say so, they do not show the older plan as the current one (lookup.py)
                publish_lookup_unavailable(self, "no_plan")
                return

            if self.should_skip_calculation() and not force_recalculate:
                _LOGGER.debug("Hash is the same, skipping calculation")
                # the cron confirmed the plan again: the lookup of the AI tools says so (lookup.py)
                publish_lookup(self, built=False)
                return

            # the plan of the other charging method (for the comparison under the departure plan) is made first: the live plan
            # changes what the checks of the car and the charger see
            result = self.build_charging_plan(energy_prediction, self.comparison_plan())
            publish_lookup(self, built=True)
            return result
        except Exception:
            # the hash is that of the last plan that was made: forget it, so the next run plans again instead of skipping
            self.last_hash_results.clear()
            # the failed plan must not leave the last lookup published as the current one; the error goes on unchanged
            publish_lookup_failed(self)
            raise

    def prepare_charging_plan(self):
        """What the plan is built from that is not in the snapshot itself: the prices, the remembered trip, the forecast type,
        the battery level expenses and the solar forecast. Returns the energy prediction, None when there is no plan to make
        (no prices loaded, or a cancelled calculation)."""
        func_name = FUNC_NAME

        if not self.price_provider.buy_prices_available():
            entity_id = self.price_provider.get_buy_price_entity_id()
            _LOGGER.error(f"{entity_id} not in entities")
            self.persistent_notification(
                self.t("ui.cheap_grid_charge_hours.entity_not_in_domain", entity=entity_id),
                title=f"{self.title} warning",
                notification_id=f"{self.name}_{func_name}_real_prices_not_found"
            )
            if not self.price_provider.prices_loaded():
                return None
            # prices have been loaded but none are online (every price sensor is down or in the wrong unit): plan on the
            # cached prices, else the price history (offline prices). Neither exists: this raises, as it always did
            # (charge_if_needed's error mode), the plan must not silently stop
            self.get_grid_prices()

        # before the solar forecast and the plan: both leave out the hours of a remembered trip
        self.update_trip_away()

        try:
            self.get_forecast_type()
            self.republish_forecast_if_changed()
            self.current_battery_level_expenses()
            energy_prediction = self.local_energy_prediction()
        except Exception as e:
            _LOGGER.error(f"Error in cheap_grid_charge_hours: {e} {type(e)}")
            raise Exception(f"Error in cheap_grid_charge_hours: {e} {type(e)}")

        return energy_prediction

    def build_charging_plan(self, energy_prediction, comparison_plan=None):  # noqa: C901 - ported as one function
        """The plan itself, from the prices, the battery and the settings now, and its overview: the part of
        cheap_grid_charge_hours after the checks. Returns chargeHours (None when the plan was cancelled).

        comparison_plan: the shadow plan of the other charging method (comparison_plan()), for the comparison under the
        departure plan; without one the overview has none. A shadow plan itself is built without, so it makes no shadow plan.

        It changes the engine (the published states and attributes, the plan, the hash results, what the checks of the
        car and the charger do on the way). A plan of other settings is therefore never run on the engine itself, but on
        a clone of it (shadow_plan(), engine/planner/shadow.py)."""
        func_name = FUNC_NAME

        # the kWh per charge limit holds while the plan is made (kwh_limit.py)
        self.start_kwh_connections(energy_prediction)
        self.hour_results = {}

        # what is paid per kWh: everything the planner compares and books as planned cost is on this basis
        grid_prices = {timestamp: self.buy_value(price) for timestamp, price in self.get_grid_prices().items()}
        sorted_by_cheapest_price = sorted(grid_prices.items(), key=lambda kv: (kv[1], kv[0]))
        self.note_known_hours(grid_prices)
        battery_expenses = deepcopy(self.battery_level_expenses)
        last_drive_efficiency = deepcopy(self.last_drive_efficiency_data)

        today = self.start_of_day()
        current_hour = self.current_hour()
        now = self.now()

        chargeHours = {}

        totalCost = 0.0
        totalkWh = 0.0

        solar_over_production = {}
        work_overview = {}
        charging_plan = {
            "workday_in_week": False,
            # a night shift that began yesterday and is not over (car_at_work)
            "shift_from_yesterday": self.shift_from_yesterday(),
        }

        cheap_average_price = []  # the average of the lowest prices, calculated once
        fill_up_price_limits = []

        trip_planned = self.is_trip_planned()
        trip_date_time = self.get_trip_date_time() if self.get_trip_date_time() != reset_datetime() and trip_planned else None
        trip_homecoming_date_time = self.get_trip_homecoming_date_time() if self.get_trip_homecoming_date_time() != reset_datetime() and trip_planned else None
        trip_range = self.get_trip_range() if self.get_trip_range() != 0.0 and trip_planned else None
        trip_target_level = self.get_trip_target_level() if self.get_trip_target_level() != 0.0 and trip_planned else None

        solar_kwh_prediction = energy_prediction[0]
        solar_price_prediction = energy_prediction[1]

        total_kwh_from_solar_available = solar_kwh_prediction['today']
        total_solar_price = [solar_price_prediction['today']]

        if self.solar_charging_enabled():
            attr_dict = {
                today.date(): f"{round(total_kwh_from_solar_available, 2)}% {round((total_kwh_from_solar_available * average(total_solar_price)), 2)}{self.t('ui.common.valuta')}"
                }

            for date in [today + datetime.timedelta(days=1), today + datetime.timedelta(days=2), today + datetime.timedelta(days=3), today + datetime.timedelta(days=4)]:
                if date.date() in solar_kwh_prediction:
                    attr_dict[date.date()] = f"{round(self.kwh_to_percentage(solar_kwh_prediction[date], include_charging_loss = True), 2)}% {round((solar_kwh_prediction[date] * solar_price_prediction[date]), 2)}{self.t('ui.common.valuta')}"
                    total_kwh_from_solar_available += solar_kwh_prediction[date]
                    total_solar_price.append(solar_price_prediction[date])

            attr_dict['Total'] = f"{round(self.kwh_to_percentage(total_kwh_from_solar_available, include_charging_loss = True), 2)}% {round(total_kwh_from_solar_available * average(total_solar_price), 2)}{self.t('ui.common.valuta')}"
            self.set_attr("charge_very_cheap_battery_level", "unused_solar_production_availability_prediction", attr_dict)
            self.set_attr("charge_ultra_cheap_battery_level", "unused_solar_production_availability_prediction", attr_dict)

        ev_charge_very_cheap_battery_level = max(0, int(round(self.get_very_cheap_grid_charging_max_battery_level() - self.kwh_to_percentage(total_kwh_from_solar_available, include_charging_loss = True), 0)))
        ev_charge_ultra_cheap_battery_level = max(0, int(round(self.get_ultra_cheap_grid_charging_max_battery_level() - self.kwh_to_percentage(total_kwh_from_solar_available, include_charging_loss = True), 0)))

        self.set_state("charge_very_cheap_battery_level", ev_charge_very_cheap_battery_level)
        self.set_state("charge_ultra_cheap_battery_level", ev_charge_ultra_cheap_battery_level)

        workday_rules =["first_workday_preparation", "second_workday_preparation", "third_workday_preparation", "fourth_workday_preparation", "fifth_workday_preparation", "sixth_workday_preparation", "seventh_workday_preparation", "eighth_workday_preparation"]
        workday_labels = [self.t(f"charging_type.{rule}.description") for rule in workday_rules]
        workday_emoji = []

        for i, rule in enumerate(workday_rules):
            workday_labels[i] =  f"{emoji_parse({rule: True})} {workday_labels[i]}"
            workday_emoji.append(f"{emoji_parse({rule: True})}")

        charging_plan_warnings = {}

        for day in range(8):
            start_of_day_datetime = self.start_of_day() + datetime.timedelta(days=day)
            end_of_day_datetime = self.end_of_day() + datetime.timedelta(days=day)
            day_text = day_of_week_text(end_of_day_datetime)

            charging_plan[day] = {
                "start_of_day": start_of_day_datetime,
                "end_of_day": end_of_day_datetime,
                "trip": False,
                "trip_goto": None,
                "trip_departure": None,
                "trip_homecoming": None,
                "trip_last_charging": None,
                "trip_kwh_needed": 0.0,
                "trip_battery_level_needed": 0.0,
                "trip_battery_level_above_max": 0.0,
                "trip_total_cost": 0.0,
                "trip_total_kwh": 0.0,  # bought for it, beside its cost (the departure plan)
                "offday": False,
                "offday_range_needed": 0.0,
                "offday_battery_level_needed": 0.0,
                "offday_kwh_needed": 0.0,
                "offday_total_cost": 0.0,
                "offday_total_kwh": 0.0,
                "workday": False,
                "work_range_needed": 0.0,
                "work_battery_level_needed": 0.0,
                "work_kwh_needed": 0.0,
                "work_goto": None,
                "work_departure": None,
                "work_homecoming": None,
                "work_away": False,
                "work_last_charging": None,
                "work_total_cost": 0.0,
                "work_total_kwh": 0.0,
                "total_needed_battery_level": 0.0,
                "day_text": day_text,
                "label": None,
                "emoji": "",
                "rules": [],
                "battery_level_before_work": [],
                "battery_level_after_work": [],
                "battery_level_at_midnight": [],
                "sun_departure": None,  # the departure the day's sun is split at, and the part (%) before it
                "sun_before_departure": 0.0,
                "charging_sessions": {},
                "solar_prediction": [],
                "solar_kwh_prediction": [],
                "solar_cost_prediction": [],
                "solar_prediction_corrected": False,
                # set by scheduled_planner when even every hour up to the departure is not enough (control/readiness.py notifies)
                "departure_shortfall": None,
            }

            if self.workplan_charging_enabled() and self.switch_state(f"workday_{day_text}") == "on":
                # the entered times, or with Learn departure and homecoming on the earlier departure / later homecoming of them and the learned
                departure_time, homecoming_time = self.effective_workday_times(day_text, end_of_day_datetime.date())
                work_goto = end_of_day_datetime.replace(hour=departure_time.hour, minute=departure_time.minute, second=0)

                work_departure = work_goto  # the departure as set, before it is moved for a car that is still plugged in
                work_homecoming = end_of_day_datetime.replace(hour=homecoming_time.hour, minute=homecoming_time.minute, second=0)

                # a homecoming before the departure (a night shift) is the next morning's
                night_shift = work_homecoming < work_departure
                shift_end = work_homecoming + datetime.timedelta(days=1) if night_shift else work_homecoming

                diff = minutes_between(now, work_goto)
                # from the departure minute itself (diff 0) up to the allowed time after it
                if day == 0 and not self.plan_disabled() and self.ready_to_charge() and in_between(diff, CHARGING_ALLOWED_AFTER_GOTO_TIME, 1):
                    # still plugged in at home after the departure and the target is not reached: keep charging
                    # until the allowed time after the departure has passed (the need is the same, so nothing is
                    # planned once the car has the level). Never up to or past the homecoming (the window between the
                    # departure and the homecoming would be upside down), so a short trip gives a shorter extension.
                    # (nor past midnight, where the next day's plan begins and today's departure is no longer in it)
                    midnight = datetime.datetime.combine(work_departure.date() + datetime.timedelta(days=1), datetime.time())
                    moved = min(work_goto + datetime.timedelta(minutes=-CHARGING_ALLOWED_AFTER_GOTO_TIME), shift_end - datetime.timedelta(minutes=1), midnight)
                    work_goto = max(work_goto, moved)
                # away from home on today's workday: the way there is already driven (in the battery level),
                # only the way back (half the distance) is left
                # a night shift is under way only from its departure: before it the car is at home or on an errand, and in
                # the early hours on yesterday's shift (shift_from_yesterday)
                under_way = (work_departure <= now < shift_end) if night_shift else now < work_homecoming
                away_on_workday = day == 0 and under_way and not self.car_seen_home()
                if away_on_workday:
                    work_goto = max(work_goto, now)

                if (day == 0 and (now < work_goto or away_on_workday)) or day > 0:

                    charging_plan['workday_in_week'] = True
                    charging_plan[day]['workday'] = True

                    charging_plan[day]['work_goto'] = work_goto
                    charging_plan[day]['work_departure'] = work_departure
                    charging_plan[day]['work_homecoming'] = work_homecoming
                    charging_plan[day]['work_away'] = away_on_workday

                    charging_plan[day]['work_last_charging'] = self.last_charging_hour(work_goto)

                    charging_plan[day]['work_range_needed'] = self.get_entity_daily_distance(day_text = day_text)
                    if away_on_workday:
                        charging_plan[day]['work_range_needed'] /= 2
                    # at the forecast temperature while the car is away (switch temperature_efficiency), else the learned km/kWh
                    charging_plan[day]['work_battery_level_needed'] = self.calc_distance_to_battery_level_for(charging_plan[day]['work_range_needed'], work_goto, work_homecoming)

                    if len(workday_labels) > 0:
                        charging_plan[day]['label'] = workday_labels.pop(0)
                        charging_plan[day]['emoji'] = workday_emoji.pop(0)
                        charging_plan[day]['rules'].append(workday_rules.pop(0))

                    if charging_plan[day]['work_goto'] == charging_plan[day]['work_homecoming']:
                        self.charging_plan_warnings_add(charging_plan_warnings, "work", self.t('ui.cheap_grid_charge_hours.work_goto_equals_work_homecoming', day=self.t(f'ui.calendar.weekday_names.{day_of_week_text(end_of_day_datetime)}')))

                    if charging_plan[day]['work_range_needed'] == 0.0:
                        self.charging_plan_warnings_add(charging_plan_warnings, "work", self.t('ui.cheap_grid_charge_hours.work_distance_zero', day=self.t(f'ui.calendar.weekday_names.{day_of_week_text(end_of_day_datetime)}')))

            if self.is_trip_planned() and trip_date_time and day == days_between(self.now(), trip_date_time):
                charging_plan[day]['trip'] = True
                charging_plan[day]['trip_goto'] = trip_date_time
                charging_plan[day]['trip_departure'] = trip_date_time  # as set, before trip_goto is moved for a car that is still plugged in
                charging_plan[day]['trip_homecoming'] = trip_homecoming_date_time

                diff = minutes_between(now, charging_plan[day]['trip_goto'])
                if day == 0 and not self.plan_disabled() and self.ready_to_charge() and in_between(diff, CHARGING_ALLOWED_AFTER_GOTO_TIME, 1):
                    moved = charging_plan[day]['trip_goto'] + datetime.timedelta(minutes=-CHARGING_ALLOWED_AFTER_GOTO_TIME)
                    if trip_homecoming_date_time:
                        moved = min(moved, trip_homecoming_date_time - datetime.timedelta(minutes=1))
                    charging_plan[day]['trip_goto'] = max(charging_plan[day]['trip_goto'], moved)

                charging_plan[day]['trip_last_charging'] = self.last_charging_hour(charging_plan[day]['trip_goto'])
                charging_plan[day]['rules'].append("trip")

                if trip_range:
                    needed = self.range_to_battery_level(
                        trip_range, self.get_min_trip_battery_level(), trip_date_time, drive=self.trip_drive_window(charging_plan[day]), most=None
                    )
                    charging_plan[day]['trip_battery_level_uncapped'] = needed  # the notice says by how much it is too much
                    charging_plan[day]['trip_battery_level_needed'] = min(needed, 100.0)
                    trip_target_level = charging_plan[day]['trip_battery_level_needed']
                elif trip_target_level:
                    charging_plan[day]['trip_battery_level_needed'] = trip_target_level

                max_recommended_battery_level = max(self.get_max_recommended_charge_limit_battery_level(), self.level_after_way_home(charging_plan))

                if charging_plan[day]['trip_battery_level_needed'] > max_recommended_battery_level and self.now() <= charging_plan[day]['trip_goto']:
                    charging_plan[day]['trip_battery_level_above_max'] = charging_plan[day]['trip_battery_level_needed'] - max_recommended_battery_level
                    charging_plan[day]['trip_battery_level_needed'] -= charging_plan[day]['trip_battery_level_above_max']
                    trip_kwh_needed = self.percentage_to_kwh(charging_plan[day]['trip_battery_level_above_max'], include_charging_loss=True)
                    # every hour there is, as far as the plan reaches, is a candidate, and as much of them is taken as is needed
                    # (below). A lower cap would be used up by hours the filters below drop, before the hours right before the
                    # departure are reached
                    charging_hours = 24 * 8
                    # with the learned charging power the limits fall on the way up: booked in clock order, each from its level
                    on_curve = self.soc_power_learning_enabled()

                    last_charging = charging_plan[day]['trip_last_charging']

                    # a trip after the homecoming from work: the car is home again, so the part above the max level is charged then
                    trip_after_work_homecoming = bool(charging_plan[day]['workday']) and charging_plan[day]['work_goto'] < charging_plan[day]['work_homecoming'] < charging_plan[day]['trip_goto']

                    if (charging_plan[day]['workday'] and not trip_after_work_homecoming and
                    ((charging_plan[day]['trip_last_charging'] < charging_plan[day]['work_homecoming'] and charging_plan[day]['trip_last_charging'] > charging_plan[day]['work_last_charging']) or
                    (self.now() > charging_plan[day]['work_last_charging'] and self.level_after_way_home(charging_plan) < max_recommended_battery_level))):
                        charging_plan[day]['trip_last_charging'] = max(charging_plan[day]['work_last_charging'], self.current_hour())
                        last_charging = charging_plan[day]['trip_last_charging']

                    # back from the last charging hour, never before the current hour; if that is not enough hours
                    # (the car is inside the buffer) the missing ones are the hours after it, up to the departure
                    # (not in the hours the car is at work on the same day)
                    def car_is_at_work(moment):
                        return self.car_at_work(charging_plan, moment)

                    # the car comes home from work before the trip: the hour it comes home in counts with the time at home
                    # (booked from the homecoming, see price_starts below)
                    home_again = charging_plan[day]['work_homecoming'] if trip_after_work_homecoming else None

                    def car_is_away_all_hour(slot):
                        return car_is_at_work(slot) and not (home_again and slot == reset_time_to_hour(home_again))

                    slots = []
                    if trip_after_work_homecoming and last_charging < charging_plan[day]['work_homecoming']:
                        # the last charging hour is while the car is at work: the buffer is only a buffer, so the hours after the homecoming are used
                        slot = max(reset_time_to_hour(charging_plan[day]['work_homecoming']), self.current_hour())
                        while len(slots) < charging_hours and slot < reset_time_to_hour(charging_plan[day]['trip_goto']):
                            slots.append(slot)
                            slot += datetime.timedelta(hours=1)
                    after_homecoming = len(slots)
                    slot = last_charging
                    while len(slots) < charging_hours and slot >= self.current_hour():
                        if not car_is_away_all_hour(slot):
                            slots.append(slot)
                        slot -= datetime.timedelta(hours=1)
                    slot = last_charging + datetime.timedelta(hours=1)
                    while len(slots) < charging_hours and slot < reset_time_to_hour(charging_plan[day]['trip_goto']):
                        if not car_is_away_all_hour(slot):
                            slots.append(slot)
                        slot += datetime.timedelta(hours=1)

                    slot_level = max_recommended_battery_level
                    # each hour as its price periods (an hour or shorter): from the last backwards for the hours up to the last
                    # charging hour, so the ones right before it are taken first; else from the first onwards
                    starts_in = defaultdict(list)
                    for start in grid_prices:
                        starts_in[reset_time_to_hour(start)].append(start)

                    def can_charge_in(start):
                        # nothing from the departure on (the hours of the loops above can reach into it: in the departure
                        # hour itself the last charging hour is the current one)
                        if start >= charging_plan[day]['trip_goto']:
                            return False
                        if start < self.now() and self.price_period_end(start) <= self.now():
                            return False
                        if self.away_on_remembered_trip(start):
                            return False
                        if home_again and start >= charging_plan[day]['work_goto']:
                            # home for some of the period is enough
                            return self.price_period_end(start) > home_again
                        return not car_is_at_work(start)

                    uses_hours_after_work = trip_after_work_homecoming and last_charging < charging_plan[day]['work_homecoming']
                    first_periods, other_periods = [], []
                    for index, hour in enumerate(slots):
                        hour = reset_time_to_hour(hour)
                        after_work = index < after_homecoming
                        latest_first = not after_work and hour <= reset_time_to_hour(last_charging)
                        (first_periods if after_work else other_periods).extend(sorted(
                            (start for start in starts_in.get(hour, ()) if can_charge_in(start)), reverse=latest_first
                        ))
                    # the loops above stop before the departure hour: its periods that end by the departure count too, after
                    # the hours after work, else last (they are inside the buffer before the departure)
                    (first_periods if uses_hours_after_work else other_periods).extend(sorted(
                        start for start in starts_in.get(reset_time_to_hour(charging_plan[day]['trip_goto']), ())
                        if self.price_period_end(start) <= charging_plan[day]['trip_goto'] and can_charge_in(start)
                    ))
                    # an hour from the homecoming to the trip can be in two of the passes above: once is all it gives
                    periods = list(dict.fromkeys(first_periods + other_periods))
                    if trip_after_work_homecoming:
                        # what does not fit between the homecoming and the departure lies before work, not the other way round
                        # (the walk back goes past the work day before it comes to the hours inside the buffer)
                        periods.sort(key=lambda start: start < charging_plan[day]['work_goto'])
                    # the period the car comes home in is booked from the homecoming, as change_timestamp_with_minutes() books it
                    # for the rest of the plan: it holds only the time at home, and both use the same booking.
                    # price_starts: booking time -> the start of its price period
                    price_starts = {
                        home_again if home_again and start < home_again < self.price_period_end(start) else start: start
                        for start in periods
                    }
                    # not before the car is home from an earlier day's work: it is away then, and the drive would use what
                    # was charged before it
                    home_from = max((
                        self.shift_window(charging_plan[before])[1] for before in range(day)
                        if charging_plan[before]['workday'] and charging_plan[before]['work_homecoming']
                    ), default=None)
                    # a period without a price can't be booked: another one has to give its energy
                    # (nor in a quiet hour, unless the others do not give enough)
                    price_of = {timestamp: grid_prices[start] for timestamp, start in price_starts.items()}
                    slots = self.slots_for_the_charging_curve(
                        self.quiet_hours_last([start for start in price_starts if home_from is None or start >= home_from], price_of),
                        chargeHours, max_recommended_battery_level,
                        max_recommended_battery_level + charging_plan[day]['trip_battery_level_above_max'],
                        charging_plan[day]['trip_goto'],
                    )
                    if self.plan_disabled():  # Always charge and Do not charge: the trip's need is kept, nothing is booked for it
                        slots = []
                    # on the curve in the order of the clock: the first period charges from the lowest level. But when the kWh
                    # per charge limit does not have room for it all, the open hours take it before the quiet ones
                    if on_curve:
                        quiet_last = self.kwh_connections is not None and any(
                            self.grid_blocked(slot) and self.kwh_connections.room(charging_plan, chargeHours, slot) < trip_kwh_needed for slot in slots
                        )
                        slots = sorted(slots, key=lambda slot: (quiet_last and self.grid_blocked(slot), slot))
                    for timestamp in slots:
                        if self.quiet_hour_not_worth_it(timestamp, trip_kwh_needed):
                            continue
                        if self.kwh_connections is not None and trip_kwh_needed > 0.0 and self.kwh_limit_room(charging_plan, chargeHours, timestamp, trip_kwh_needed) <= 0.0:
                            continue  # nothing is left of the kWh per charge limit for this period (kwh_limit.py)

                        try:
                            hour_in_chargeHours, kwh_available = self.kwh_available_in_hour(chargeHours, timestamp)
                            price = grid_prices[price_starts[timestamp]]
                            very_cheap_price, ultra_cheap_price = self.cheap_price_check(cheap_average_price, grid_prices, price)

                            trip_kwh_needed, totalCost, totalkWh, battery_level_added, cost_added = self.add_to_charge_hours(chargeHours, charging_plan, trip_kwh_needed, totalCost, totalkWh, timestamp, price, very_cheap_price, ultra_cheap_price, kwh_available, slot_level, None, trip_target_level, ['trip'], charging_plan[day]['trip_goto'], departure_needs_it=True)
                            if timestamp not in chargeHours:
                                continue  # nothing was booked (no room, or a rest below a hundredth of a kWh)
                            if on_curve:
                                slot_level += battery_level_added
                            kwh_added = self.percentage_to_kwh(battery_level_added, include_charging_loss=False)
                            charging_plan[day]['trip_kwh_needed'] += kwh_added
                            charging_plan[day]["trip_total_cost"] += chargeHours[timestamp]["Cost"] or 0.0
                            charging_plan[day]["trip_total_kwh"] += chargeHours[timestamp]["kWh"]

                            charging_sessions_id = "battery_level_before_work"

                            work_goto = charging_plan[day]['work_goto']
                            if not charging_plan[day]['work_goto']:
                                work_goto = charging_plan[day]['end_of_day']

                            # charged after the work departure only counts after work; before it, in both (the normal charge
                            # before work must see it, or it fills the battery past 100 %)
                            if charging_plan[day]['trip_goto'] >= work_goto and timestamp >= work_goto:
                                charging_plan[day]['battery_level_after_work'].append(battery_level_added)
                                charging_sessions_id = "battery_level_after_work"
                            else:
                                charging_plan[day]['battery_level_before_work'].append(battery_level_added)
                                charging_plan[day]['battery_level_after_work'].append(battery_level_added)

                            if charging_sessions_id not in charging_plan[day]['charging_sessions']:
                                charging_plan[day]['charging_sessions'][charging_sessions_id] = {}
                            charging_plan[day]['charging_sessions'][charging_sessions_id][timestamp] = chargeHours[timestamp]
                        except Exception as e:
                            _LOGGER.warning(f"Date not yet in database: {timestamp} ({e})")
            elif self.drives_typical_distance(charging_plan[day], day_text, trip_date_time, trip_homecoming_date_time):
                # the days without work (every charging method, with or without the work plan): the typical daily distance (or
                # the weekday's learned one) is driven, whatever charges for it. Not a day on a trip: the trip's own level is used then
                charging_plan[day]['offday'] = True
                charging_plan[day]['offday_range_needed'] = self.get_entity_daily_distance(day_text=day_text, day_off=True)
                if day == 0 and not self.fill_up_charging_enabled():
                    # Foresighted AI charging and Smart count on what is left of today's driving (the car is plugged in in the
                    # evening: its day is done). Weekly charging counts a whole day, as it plans for the next one
                    charging_plan[day]['offday_range_needed'] *= self.day_drive_left(charging_plan[day], now)
                charging_plan[day]['offday_battery_level_needed'] = self.calc_distance_to_battery_level_for(
                    charging_plan[day]['offday_range_needed'], *self.day_drive_window(charging_plan[day], now)
                )
                charging_plan[day]['offday_kwh_needed'] = self.percentage_to_kwh(charging_plan[day]['offday_battery_level_needed'], include_charging_loss=True)
                method_mark = 'fill_up' if self.fill_up_charging_enabled() else 'smart' if self.smart_charging_enabled() else 'typical_distance'
                if method_mark != 'typical_distance' or charging_plan[day]['offday_battery_level_needed'] > 0.0:
                    charging_plan[day]['emoji'] = emoji_parse({method_mark: True})

            charging_plan[day]['trip_battery_level_needed'] = max(charging_plan[day]['trip_battery_level_needed'], 0.0)

            charging_plan[day]['total_needed_battery_level'] = (charging_plan[day]['work_battery_level_needed'] + self.get_min_daily_battery_level()) if charging_plan[day]['workday'] else 0.0
            charging_plan[day]['total_needed_battery_level'] += charging_plan[day]['trip_battery_level_needed'] + charging_plan[day]['trip_battery_level_above_max']
            charging_plan[day]['total_needed_battery_level'] = min(round_up(charging_plan[day]['total_needed_battery_level']), 100.0)

            total_solar_available = 0.0
            total_solar_available_price = []

            if self.solar_charging_enabled():
                if day == 0:# and ((charging_plan[day]['workday'] and self.now() >= charging_plan[day]['work_homecoming']) or not charging_plan[day]['workday']):
                    total_solar_available += solar_kwh_prediction['today']
                    total_solar_available_price.append(solar_price_prediction['today'])
                elif 1 <= day <= 5 and (today + datetime.timedelta(days=day)) in solar_kwh_prediction:
                    total_solar_available += solar_kwh_prediction[today + datetime.timedelta(days=day)]
                    total_solar_available_price.append(solar_price_prediction[today + datetime.timedelta(days=day)])
                else:
                    total_solar_available += solar_kwh_prediction['avg']
                    total_solar_available_price.append(solar_price_prediction['avg'])

            # solar charges at a low power, with its own (measured) charging loss
            charging_plan[day]['solar_prediction'].append(round(self.kwh_to_percentage(total_solar_available, include_charging_loss = True, kw = self.solar_charging_kw()), 2))
            charging_plan[day]['solar_kwh_prediction'].append(round(total_solar_available, 2))
            charging_plan[day]['solar_cost_prediction'].append(round((total_solar_available * average(total_solar_available_price)), 2))

            """charging_plan[day]['solar_prediction'] = max(charging_plan[day]['solar_prediction'], 0.0)
            charging_plan[day]['solar_kwh_prediction'] = max(charging_plan[day]['solar_kwh_prediction'], 0.0)
            charging_plan[day]['solar_cost_prediction'] = max(charging_plan[day]['solar_cost_prediction'], 0.0)"""

            if not charging_plan[day]['rules']:
                charging_plan[day]['rules'].append("no_rule")

        if charging_plan_warnings:
            warning_message = []
            for plan in charging_plan_warnings.keys():
                for warning in charging_plan_warnings[plan]:
                    warning_message.append(f"- **{warning}**\n")
            self.persistent_notification(
                "".join(warning_message),
                title=f"{self.title} {self.t('ui.cheap_grid_charge_hours.workplan_settings_error')}",
                notification_id=f"{self.name}_{func_name}_charging_plan_warnings"
            )

        try:
            totalCost, totalkWh = self.future_charging(battery_expenses, chargeHours, charging_plan, cheap_average_price, current_hour, fill_up_price_limits, grid_prices, now, solar_over_production, sorted_by_cheapest_price, trip_date_time, trip_homecoming_date_time, trip_range, work_overview, totalCost, totalkWh)
        except Exception as e:
            _LOGGER.error(f"Error in future_charging: {e} {type(e)}")
            raise Exception(f"Error in future_charging: {e} {type(e)}")

        # the same charging in fewer blocks, when the user lets it cost something (blocks.py)
        extra_cost, extra_kwh = self.collect_blocks(charging_plan, chargeHours, grid_prices, work_overview, (trip_date_time, trip_homecoming_date_time))
        totalCost, totalkWh = totalCost + extra_cost, round(totalkWh + extra_kwh, 2)
        self.finish_kwh_connections(charging_plan, chargeHours)
        chargeHours['total_cost'] = totalCost
        chargeHours['total_kwh'] = totalkWh
        chargeHours['total_procent'] = round(self.kwh_to_percentage(totalkWh, include_charging_loss = True), 2)

        expensiveList = []
        expensiveDict = {}

        for timestamp, price in self.get_expensive_hours().items():
            expensiveList.append(timestamp)
            expensiveDict[str(timestamp)] = f"{price:.2f} {self.t('ui.common.valuta')}"

        self.set_attr("forced_charging_daily_battery_level", "expensive_hours", dict(sorted(expensiveDict.items())))
        chargeHours['expensive_hours'] = expensiveList

        todays_max_battery_level = max(sum(charging_plan[0]["battery_level_before_work"]), sum(charging_plan[0]["battery_level_at_midnight"]), sum(charging_plan[0]["battery_level_after_work"]))
        tomorrow_max_battery_level = max(sum(charging_plan[1]["battery_level_before_work"]), sum(charging_plan[1]["battery_level_at_midnight"]), sum(charging_plan[1]["battery_level_after_work"]))
        chargeHours['max_charging_level_today'] = round(max(todays_max_battery_level, tomorrow_max_battery_level, charging_plan[0]['total_needed_battery_level'], charging_plan[1]['total_needed_battery_level'], self.get_min_charge_limit_battery_level()), 2)

        if chargeHours['max_charging_level_today'] > self.get_max_recommended_charge_limit_battery_level():
            chargeHours['max_charging_level_today'] = max(self.get_max_recommended_charge_limit_battery_level(), self.get_trip_target_level())

        '''_LOGGER.error(f"todays_max_battery_level:{todays_max_battery_level}")
        _LOGGER.error(f"tomorrow_max_battery_level:{tomorrow_max_battery_level}")
        _LOGGER.error(f"charging_plan[day]['total_needed_battery_level']:{charging_plan[day]['total_needed_battery_level']}")
        _LOGGER.error(f"get_min_charge_limit_battery_level:{self.get_min_charge_limit_battery_level()}")
        _LOGGER.error(f"chargeHours['max_charging_level_today']:{chargeHours['max_charging_level_today']}")'''

        for day in charging_plan.keys():
            if not isinstance(day, int): continue
            charging_plan[day]['battery_level_before_work_sum'] = round(sum(charging_plan[day]['battery_level_before_work']), 3)
            charging_plan[day]['battery_level_after_work_sum'] = round(sum(charging_plan[day]['battery_level_after_work']), 3)
            charging_plan[day]['battery_level_at_midnight_sum'] = round(sum(charging_plan[day]['battery_level_at_midnight']), 3)
            charging_plan[day]['solar_prediction_sum'] = round(sum(charging_plan[day]['solar_prediction']), 3)
            charging_plan[day]['solar_kwh_prediction_sum'] = round(sum(charging_plan[day]['solar_kwh_prediction']), 3)
            charging_plan[day]['solar_cost_prediction_sum'] = round(sum(charging_plan[day]['solar_cost_prediction']), 3)

        key_list = ["battery_level_before_work", "battery_level_after_work", "battery_level_at_midnight", "solar_prediction", "solar_kwh_prediction", "solar_cost_prediction"]
        for day in charging_plan.keys():
            if not isinstance(day, int): continue
            for key in key_list:
                if key in charging_plan[day]:
                    charging_plan[day][key] = [round(value, 3) for value in charging_plan[day][key]]

        charging_plan_attr = dict()
        charging_hours_attr = dict()
        try:
            for key, value in charging_plan.items():
                if isinstance(key, int):
                    title = f"Day {key} {str(value['day_text']).capitalize().replace('_', ' ')} ({value['label'] if value['label'] else ''})"
                    charging_plan_attr[title] = {}
                    for k, v in value.items():
                        if "_sum" in k or k == "total_needed_battery_level" and v:
                            charging_plan_attr[title][str(k).capitalize().replace("_", " ").replace("sum", "")] = f"{v:.2f}%"

                        if "solar_" in k and "_sum" in k and v:
                            if "kwh" in k:
                                charging_plan_attr[title][str(k).capitalize().replace("_", " ")] = f"{v:.2f} kWh"
                            elif "cost" in k:
                                charging_plan_attr[title][str(k).capitalize().replace("_", " ")] = f"{v:.2f} {self.t('ui.common.valuta')}"
                            else :
                                charging_plan_attr[title][str(k).capitalize().replace("_", " ")] = f"{v:.2f}%"

                        if (k == "workday" and v) or (k == "trip" and v):
                            if k == "workday":
                                charging_plan_attr[title]["Work goto"] = f"{value['work_departure'] or value['work_goto']}"
                                charging_plan_attr[title]["Work homecoming"] = f"{value['work_homecoming']}"
                                charging_plan_attr[title]["Work last_charging"] = f"{value['work_last_charging']}"
                                charging_plan_attr[title]["Work range_needed"] = f"{value['work_range_needed']} {self.t('ui.common.distance_type')}"
                                charging_plan_attr[title]["Work total_cost"] = f"{self.price_text(None if value.get('cost_unknown') else value['work_total_cost'])} {self.t('ui.common.valuta')}"
                                charging_plan_attr[title]["Work battery level needed"] = f"{value['work_battery_level_needed']:.2f}%"
                                charging_plan_attr[title]["Work kwh_needed"] = f"{value['work_kwh_needed']:.2f} kWh"
                            if k == "trip":
                                charging_plan_attr[title]["Trip goto"] = f"{value['trip_departure'] or value['trip_goto']}"
                                charging_plan_attr[title]["Trip homecoming"] = f"{value['trip_homecoming']}"
                                charging_plan_attr[title]["Trip last charging"] = f"{value['trip_last_charging']}"
                                charging_plan_attr[title]["Trip total cost"] = f"{self.price_text(None if value.get('cost_unknown') else value['trip_total_cost'])} {self.t('ui.common.valuta')}"
                                charging_plan_attr[title]["Trip battery level needed"] = f"{value['trip_battery_level_needed']:.2f}%"
                                charging_plan_attr[title]["Trip battery level above max"] = f"{value['trip_battery_level_above_max']:.2f}%"
                                charging_plan_attr[title]["Trip kWh needed"] = f"{value['trip_kwh_needed']:.2f} kWh"
                    charging_plan_attr[title] = dict(sorted(charging_plan_attr[title].items()))
        except Exception as e:
            _LOGGER.error(f"Failed to create charging plan attributes: {e} {type(e)}")
            _LOGGER.error(f"charging_plan:\n{pformat(charging_plan, width=200, compact=True)}")

        try:
            for key, value in chargeHours.items():
                if key == "expensive_hours":
                    charging_hours_attr[str(key).capitalize().replace("_", " ")] = value
                elif key == "max_charging_level_today":
                    charging_hours_attr[str(key).capitalize().replace("_", " ")] = f"{value:.2f}%" if value else "0.0%"
                elif key == "total_procent":
                    charging_hours_attr[str(key).capitalize().replace("_", " ")] = f"{value:.2f}%"
                elif key == "total_kwh":
                    charging_hours_attr[str(key).capitalize().replace("_", " ")] = f"{value:.2f} kWh"
                elif key == "total_cost":
                    charging_hours_attr[str(key).capitalize().replace("_", " ")] = f"{self.total_cost_text(value, chargeHours['total_kwh'], self.unpriced_kwh(chargeHours))} {self.t('ui.common.valuta')}"
                else:
                    charging_hours_attr[str(key)] = [f"{value['battery_level']:.2f}%", f"{value['kWh']:.2f} kWh", "–" if value['Cost'] is None else f"{value['Cost']:.2f}{self.t('ui.common.valuta')}"]
        except Exception as e:
            _LOGGER.error(f"Failed to create charging plan charging_hours attributes: {e} {type(e)}")
            _LOGGER.error(f"charging_plan:\n{pformat(charging_plan, width=200, compact=True)}")

        self.set_attr("current_charging_rule", "charging_plan", charging_plan_attr)
        self.set_attr("current_charging_rule", "charging_hours", charging_hours_attr)

        # Plain data for the dashboard charts: each price-period charge and the expected battery level.
        # End is the time the planned kWh (from the grid) are charged at the hour's capacity less its sun, capped at the price
        # interval.
        self.set_attr("current_charging_rule", "charge_plan", [
            {"time": timestamp.isoformat(), "end": self.charge_plan_end(timestamp, value["kWh"]).isoformat(), "kwh": value["kWh"], "battery_level": value["battery_level"], "price": value["Price"], "cost": value["Cost"], "emoji": emoji_parse(value)}
            for timestamp, value in sorted((k, v) for k, v in chargeHours.items() if isinstance(k, datetime.datetime))
        ])
        driving = self.planned_driving(charging_plan, now)
        self.publish_temperature_efficiency(now)
        self.set_attr("current_charging_rule", "battery_forecast", self.battery_forecast_flow(charging_plan, chargeHours, now, driving))
        # the planned driving for the chart's bars, overlapping driving is added up there
        # spread: true marks a day without work or trip driven spread over the day: it starts at 06:00 (today at now after
        # that), so a departure check must skip it
        self.set_attr("current_charging_rule", "distance_forecast", [
            {"time": max(planned["start"], now).isoformat(), "end": planned["end"].isoformat(), "km": round(planned["km"], 0),
             **({"spread": True} if planned.get("spread") else {})}
            for planned in driving if planned["end"] > max(planned["start"], now) and planned["km"] > 0.0
        ])

        old_charge_hours = deepcopy(self.charge_hours)

        self.charging_plan = charging_plan
        self.charge_hours = chargeHours

        if check_next_24_hours_diff(old_charge_hours, chargeHours, self.now()) and old_charge_hours:
            self.append_overview_output("Charging plan changed, next 24 hours updated")

        overview = []

        try:
            if last_drive_efficiency:
                # no price of the drive (None): a dash, not a 0 price; the rest of the block is still shown
                cost_known = last_drive_efficiency['cost'] is not None
                cost_per_distance = round(last_drive_efficiency['cost'] / last_drive_efficiency['distance'], 2) if cost_known and last_drive_efficiency['distance'] > 0 else 0.0

                overview.append("<center>\n")
                overview.append(f"## 🛣️ {self.t('ui.cheap_grid_charge_hours.last_drive_efficiency.title')} ##")
                overview.append("|  |  |")
                overview.append("|:---|---:|")
                overview.append(f"| **📅 {self.t('ui.cheap_grid_charge_hours.last_drive_efficiency.drive_date')}** | **{date_to_string(last_drive_efficiency['timestamp'], format='%d/%m %H:%M')}** |")
                overview.append(f"| **🚗 {self.t('ui.cheap_grid_charge_hours.last_drive_efficiency.last_distance')}** | **{round(last_drive_efficiency['distance'], 1):.1f} {self.t('ui.common.distance_type')}** |")
                overview.append(f"| **🔋 {self.t('ui.cheap_grid_charge_hours.last_drive_efficiency.used_battery')}** | **{round(last_drive_efficiency['usedBattery'], 1):.1f}% ({round(last_drive_efficiency['usedkWh'], 2):.2f} kWh)** |")
                cost_text = "–" if not cost_known else f"{round(last_drive_efficiency['cost'], 2):.2f} {self.t('ui.common.valuta')} ({cost_per_distance:.2f} {self.t('ui.common.valuta_distance')})"
                overview.append(f"| **💰 {self.t('ui.common.expense')}** | **{cost_text}** |")
                overview.append(f"| **📊 {self.t('ui.common.drive_efficiency')}** | **{round(last_drive_efficiency['efficiency'], 1):.1f}%** |")
                overview.append(f"| **📏 {self.t('ui.cheap_grid_charge_hours.last_drive_efficiency.distance_per_kwh')}** | **{round(last_drive_efficiency['distancePerkWh'], 2):.2f} {self.t('ui.common.distance_kwh')} ({last_drive_efficiency['wh_km']} {self.t('ui.common.wh_distance')})** |")
                overview.append("***")
                overview.append("</center>\n")
        except Exception as e:
            _LOGGER.error(f"Failed to calculate last drive efficiency: {e} {type(e)}")

        try:
            battery_level_expenses_report = battery_expenses.get("battery_level_expenses_cost", 0.0)
            battery_level_expenses_kwh_report = battery_expenses.get("battery_level_expenses_kwh", 0.0)
            battery_level_expenses_solar_percentage_report = battery_expenses.get("battery_level_expenses_solar_percentage", 0.0)
            battery_level_expenses_unit_report = battery_expenses.get('battery_level_expenses_unit', 0.0)

            if battery_level_expenses_kwh_report > 0.0:
                overview.append("<center>\n")
                overview.append(f"## 🔎 {self.t('ui.cheap_grid_charge_hours.battery_level_expenses.title')} ##")
                overview.append("|  |  |")
                overview.append("|:---|---:|")
                overview.append(f"| **🔋 {self.t('ui.cheap_grid_charge_hours.battery_level_expenses.current_battery_level')}** | **{round(self.battery_level(), 0):.0f}% {round(battery_level_expenses_kwh_report, 1):.1f} kWh** |")

                if battery_level_expenses_solar_percentage_report > 0.0:
                    overview.append(f"| **☀️ {self.t('ui.cheap_grid_charge_hours.battery_level_expenses.solar_share')}** | **{round(battery_level_expenses_solar_percentage_report,0):.0f}% {round(self.percentage_to_kwh(battery_level_expenses_solar_percentage_report), 1)} kWh** |")

                expense_text = "–" if battery_level_expenses_unit_report is None else f"{round(battery_level_expenses_report, 2):.2f} {self.t('ui.common.valuta')}"
                overview.append(f"| **💰 {self.t('ui.common.expense')}** | **{expense_text}** |")
                overview.append(f"| **🧮 {self.t('ui.cheap_grid_charge_hours.battery_level_expenses.unit_price')}** | {"–" if battery_level_expenses_unit_report is None else f"{round(self.percentage_to_kwh(battery_level_expenses_unit_report, include_charging_loss=True), 2):.2f} {self.t('ui.common.valuta_percentage')}<br>**{round(battery_level_expenses_unit_report, 2):.2f} {self.t('ui.common.valuta_kwh')}**"} |")
                unpriced_report = round(battery_expenses.get("battery_level_expenses_unpriced_kwh", 0.0), 1)
                if unpriced_report > 0.0:
                    overview.append(f"\n{self.t('ui.common.kwh_without_price', kwh=unpriced_report)}\n")
                overview.append("</center>\n")
                overview.append("***")
        except Exception as e:
            _LOGGER.error(f"Failed to calculate battery level cost: {e} {type(e)}")

        try:
            sorted_charge_hours = sorted(
                {k: v for k, v in chargeHours.items() if isinstance(k, datetime.datetime)}.items(),
                key=lambda kv: kv[0]
            )

            merged_intervals, has_combined = self.merge_charge_intervals(sorted_charge_hours)

            overview.append("<center>\n")
            overview.append(f"## 📖 {self.t('ui.cheap_grid_charge_hours.charging_overview_title')} ##")
            if self.kwh_limit_plan and self.kwh_limit_plan.get("cut", 0.0) > 0.0:
                # the plan charges less than it would without the kWh per charge limit: it says why
                overview.append(f"\n⛔ {self.t('ui.cheap_grid_charge_hours.kwh_limit', **{key: f'{value:g}' for key, value in self.kwh_limit_plan.items()})}\n")
            if self.kwh_per_charge_uncounted():
                overview.append(f"\n⚠️ {self.t('ui.cheap_grid_charge_hours.kwh_limit_uncounted')}\n")
            overview.extend(self.hour_rules_overview(chargeHours, charging_plan))
            overview.extend(self.blocks_overview())

            if merged_intervals:
                overview.append(f"|  | {self.t('ui.common.time')} | % | kWh | {self.t('ui.common.valuta_kwh')} | {self.t('ui.common.price')} |")
                overview.append("|---:|:---:|---:|---:|:---:|---:|")

                for d in merged_intervals:
                    if d['start'] == d['end']:
                        time_range = f"{d['start'].strftime('%d/%m %H:%M')}"
                    elif d['start'].date() == d['end'].date():
                        time_range = f"{d['start'].strftime('%d/%m %H:%M')}-{d['end'].strftime('%H:%M')}"
                    else:
                        time_range = f"{d['start'].strftime('%d/%m %H:%M')}-{d['end'].strftime('%d/%m %H:%M')}"

                    overview.append(f"| {emoji_text_format(d['type'], group_size=3)} | **{time_range}** | **{int(round(d['percentage'], 0))}** | **{d['kWh']:.2f}** | **{self.price_text(d['unit'])}** | **{self.price_text(d['cost'])}** |")

                # the cost and the price per kWh are of the kWh that have a price; the others are told under the total
                unpriced = self.unpriced_kwh(chargeHours)
                priced = chargeHours['total_kwh'] - unpriced
                total_cost_text = self.total_cost_text(chargeHours['total_cost'], chargeHours['total_kwh'], unpriced)
                per_kwh = round(chargeHours['total_cost'] / priced, 2) if round(priced, 2) > 0.0 else "–"
                if has_combined:
                    overview.append(f"\n<details><summary><b>{self.t('ui.common.total')} {int(round(chargeHours['total_procent'],0))}% {chargeHours['total_kwh']} kWh {total_cost_text}{self.t('ui.common.valuta')} ({per_kwh} {self.t('ui.common.valuta_kwh')})</b></summary>")
                    overview.append(f"\n|  | {self.t('ui.common.time')} | % | kWh | {self.t('ui.common.valuta_kwh')} | {self.t('ui.common.price')} |")
                    overview.append("|---:|:---:|---:|---:|:---:|---:|")

                    for timestamp, value in sorted_charge_hours:
                        overview.append(f"| {emoji_parse(value)} | **{timestamp.strftime('%d/%m %H:%M')}** | **{int(round(value['battery_level'], 0))}** | **{round(value['kWh'], 2):.2f}** | **{self.price_text(value['Price'])}** | **{self.price_text(value['Cost'])}** |")

                    overview.append("</details>\n")
                else:
                    overview.append(f"\n**{self.t('ui.common.total')} {int(round(chargeHours['total_procent'],0))}% {chargeHours['total_kwh']} kWh {total_cost_text}{self.t('ui.common.valuta')} ({per_kwh} {self.t('ui.common.valuta_kwh')})**")
                if unpriced > 0.0:
                    overview.append(f"\n{self.t('ui.common.kwh_without_price', kwh=unpriced)}\n")

                # all prices offline, or hours the provider has no price for, filled from the price history
                if self.grid_price_cache.get('missing_hours'):
                    def _build_header(n_pairs=4):
                        heads, aligns = [], []
                        for _ in range(n_pairs):
                            heads += [self.t('ui.common.time'), self.t('ui.common.price')]
                            aligns += [":---:", "---:"]
                        header = "| " + " | ".join(heads) + " |"
                        align  = "| " + " | ".join(aligns) + " |"
                        return header + "\n" + align

                    def _row_from_slice(slice_pairs, n_pairs=4):
                        row_cells = []

                        while len(slice_pairs) < n_pairs:
                            slice_pairs.append(("&nbsp;", "&nbsp;"))
                        for t, p in slice_pairs:
                            row_cells += [f"**{t}**", f"*{p}*"]
                        return "| " + " | ".join(row_cells) + " |"

                    overview.append(f"\n\n<details><summary><b>{self.t('ui.cheap_grid_charge_hours.offline_prices')}!!!</b></summary>\n")

                    by_day = defaultdict(list)
                    for ts, price in sorted(self.grid_price_cache["missing_hours"].items(), key=lambda kv: kv[0]):
                        by_day[ts.date()].append((ts.strftime("%H:%M"), f"{self.buy_value(price):.2f}{self.t('ui.common.valuta')}"))

                    N_PAIRS = 4

                    for day in sorted(by_day.keys()):
                        rows = by_day[day]
                        overview.append(f"\n<b>{day.strftime('%d/%m')}</b>\n")

                        header = _build_header(n_pairs=N_PAIRS)
                        overview.append(header)

                        for i in range(0, len(rows), N_PAIRS):
                            slice_pairs = rows[i:i+N_PAIRS]
                            md_row = _row_from_slice(slice_pairs[:], n_pairs=N_PAIRS)
                            overview.append(md_row)
                        overview.append("")

                    overview.append("\n</details>\n\n")

                if work_overview:
                    overview.append("***")
            else:
                if self.plan_disabled():
                    overview.append(f"**{self.t(f'ui.cheap_grid_charge_hours.method_{self.charging_method()}')}**")
                else:
                    overview.append(f"**{self.t('ui.cheap_grid_charge_hours.no_upcoming_charging_planned')}**")

                if work_overview and self.is_solar_configured() and not self.plan_disabled():
                    overview.append(f"**{self.t('ui.cheap_grid_charge_hours.enough_solar_production')}**")

            overview.append("</center>\n")
        except Exception as e:
            _LOGGER.error(f"Failed to create charging plan overview: {e} {type(e)}")
            _LOGGER.error(f"charging_plan:\n{pformat(charging_plan, width=200, compact=True)}")
            _LOGGER.error(f"chargeHours:\n{pformat(chargeHours, width=200, compact=True)}")

        try:
            work_overview_total_kwh = []  # the needs of the rows: whether there is a total to show

            overview.append("<center>\n")
            overview.append(f"## 🗓️ {self.t('ui.cheap_grid_charge_hours.departure_plan.title')} ##")

            if work_overview:
                solar_header = f"{emoji_parse({'solar': True})}{self.t('ui.cheap_grid_charge_hours.departure_plan.sun')}" if self.is_solar_configured() else ""
                overview.append(f"|  | {self.t('ui.cheap_grid_charge_hours.departure_plan.day')} | {self.t('ui.cheap_grid_charge_hours.departure_plan.need')} | {solar_header} | {self.t('ui.common.price')} |")
                overview.append("|:---|:---:|:---:|:---:|:---:|")

                start_battery_level = self.battery_level()

                for k, d in work_overview.items():
                    work_overview_total_kwh.append(d['kwh_needed'])

                    if charging_plan[d['day']]['workday'] and now < charging_plan[d['day']]['work_goto']:
                        start_battery_level = charging_plan[d['day']]['battery_level_before_work_sum']
                    elif charging_plan[d['day']]['trip'] and now < charging_plan[d['day']]['trip_goto']:
                        if charging_plan[d['day']]['workday'] and charging_plan[d['day']]['trip_goto'] < charging_plan[d['day']]['work_goto']:
                            start_battery_level = charging_plan[d['day']]['battery_level_before_work_sum']
                        else:
                            start_battery_level = charging_plan[d['day']]['battery_level_after_work_sum']
                    else:
                        start_battery_level = charging_plan[max(d['day'] - 1, 0)]['battery_level_at_midnight_sum']

                    # the sun that has come by this departure: the day's own sun is not in the levels before it
                    plan_day = charging_plan[d['day']]
                    goto_key = {"trip": "trip_goto", "workday": "work_goto"}.get(d["event_type"])
                    if goto_key and plan_day.get("sun_departure") == plan_day[goto_key] and now < plan_day[goto_key]:
                        sun = max(plan_day.get("sun_before_departure", 0.0), 0.0)
                        start_battery_level = min(start_battery_level + sun, max(start_battery_level, 100.0))

                    battery_usage = ""

                    if k % 1 == 0:
                        if d["event_type"] == "trip":
                            total_trip_battery_level_needed = max((charging_plan[d['day']]['trip_battery_level_needed'] + charging_plan[d['day']]['trip_battery_level_above_max'] - self.get_min_trip_battery_level()), 0.0)
                            #battery_level_before_trip_sum = int(round(charging_plan[d['day']]['battery_level_after_work_sum'],0))
                            battery_level_after_trip_sum = int(round(start_battery_level - total_trip_battery_level_needed,0))
                            battery_usage = f"<br>{emoji_parse({'battery_usage': True})}{int(round(start_battery_level,0))}-{battery_level_after_trip_sum}%"
                            start_battery_level -= total_trip_battery_level_needed
                        elif d["event_type"] == "work":
                            #battery_level_before_work_sum = int(round(charging_plan[d['day']]['battery_level_before_work_sum'],0))
                            battery_level_after_work_sum = int(round(start_battery_level - d['battery_needed'],0))
                            battery_usage = f"<br>{emoji_parse({'battery_usage': True})}{int(round(start_battery_level,0))}-{battery_level_after_work_sum}%"
                            start_battery_level -= d['battery_needed']
                        else:
                            #battery_level_at_midnight_sum = int(round(min(charging_plan[d['day']]['battery_level_at_midnight_sum'] + d['battery_needed'], 100.0),0))
                            battery_level_after_offday_sum = int(round(start_battery_level - d['battery_needed'],0))
                            battery_usage = f"<br>{emoji_parse({'battery_usage': True})}{int(round(start_battery_level,0))}-{battery_level_after_offday_sum}%"
                            start_battery_level -= d['battery_needed']

                    range_label = f"<br>{emoji_parse({'distance': True})}{int(round(d['range_needed'], 0))} {self.t('ui.common.distance_type')}" if round(d.get('range_needed') or 0.0, 0) > 0 else ""

                    d['emoji'] = f"**{emoji_text_format(d['emoji'])}**" if d['emoji'] else ""
                    d['day_string'] = f"**{d['day_string']}**" if d['day_string'] else ""
                    d['date'] = f"**{d['date']}**" if d['date'] else ""
                    # one bold italic span like the day and date: the times come in italic, and two spans side by side
                    # (***04:10*****-*17:00***) are left as stray asterisks
                    goto, homecoming = (d['goto'] or "").strip("*"), (d['homecoming'] or "").strip("*")
                    when = f"{goto}-{homecoming}" if goto and homecoming else goto
                    d['goto'] = f"***{when}***" if when else ""
                    d['battery_needed'] = f"{int(d['battery_needed'])}" if d['battery_needed'] else ""
                    d['kwh_needed'] = f"**{round(d['kwh_needed'], 1)}**" if d['kwh_needed'] else ""
                    # what is bought for the row, which can be far more than the drive it shows. The row's price can be cut to
                    # the drive's share or count stored energy and solar: then the bought kWh get their own cost beside them
                    has_bought = round(d.get('bought_kwh', 0.0), 1) > 0.0
                    # None: the row uses energy from the battery that has no known price
                    cost_text = "–" if d['cost'] is None else f"{d['cost']:.2f}"
                    cost_label = f"**{cost_text}**" if d['cost'] is None or d['cost'] or has_bought else ""
                    if has_bought:
                        bought = self.t('ui.cheap_grid_charge_hours.departure_plan.bought', kwh=f"{d['bought_kwh']:.1f}")
                        if d['bought_cost'] is not None and f"{d['bought_cost']:.2f}" != cost_text:
                            bought = f"{bought} {d['bought_cost']:.2f}{self.t('ui.common.valuta')}"
                        cost_label = f"{cost_label}<br>{bought}"
                    d['cost'] = cost_label
                    d['from_grid'] = emoji_parse({'grid_charging': True}) if d['from_grid'] > 0.0 else ""
                    d['from_battery'] = emoji_parse({'battery_stored': True}) if d['from_battery'] > 0.0 else ""
                    d['from_battery_solar'] = emoji_parse({'battery_stored': True}) if d['from_battery_solar'] > 0.0 else ""
                    d['solar'] = f"{emoji_parse({'solar': True})}{d['solar']}" if d['solar_kwh'] > 0.0 and self.is_solar_configured() else ""

                    need_label = f"**{d['from_grid']}{d['from_battery']}{d['battery_needed']}% {d['kwh_needed']}kWh{battery_usage}{range_label}**" if d['battery_needed'] or d['kwh_needed'] else ""
                    solar_label = f"**{d['from_battery_solar']}{d['solar']}**" if d['solar'] and self.is_solar_configured() else ""

                    overview.append(f"| {d['emoji']} | {d['day_string']}<br>{d['date']}<br>{d['goto']} | {need_label} | {solar_label} | {d['cost']} |")
            else:
                overview.append(f"**{self.t('ui.cheap_grid_charge_hours.departure_plan.no_departure_planned')}**")

            # (not with Always charge and Do not charge: nothing is planned, and Always charge buys all the same)
            if sum(work_overview_total_kwh) > 0.0 and not self.plan_disabled():
                # the total is what the plan buys (the charging overview's), not the sum of the rows: today's day off and
                # charging for no departure have no row, and a row's price may count stored energy and solar
                total_kwh, total_cost = float(chargeHours['total_kwh']), float(chargeHours['total_cost'])
                bought = self.t('ui.cheap_grid_charge_hours.departure_plan.bought', kwh=f"{total_kwh:.1f}")
                unpriced_kwh = self.unpriced_kwh(chargeHours)
                priced_kwh = total_kwh - unpriced_kwh
                per_kwh = f"{total_cost / priced_kwh:.2f}" if round(priced_kwh, 2) > 0.0 else "–"
                overview.append(f"\n**{self.t('ui.common.total')} {bought} {self.total_cost_text(total_cost, total_kwh, unpriced_kwh)}{self.t('ui.common.valuta')} ({per_kwh} {self.t('ui.common.valuta_kwh')})**")

                work_overview_solar_text = f"{self.t('ui.cheap_grid_charge_hours.departure_plan.solar')} & " if self.is_solar_configured() else ""
                overview.append(f"##### 📎{self.t('ui.cheap_grid_charge_hours.departure_plan.plan_include_estimations', work_overview_solar_text=work_overview_solar_text)} #####")

            # what the other charging method would plan (a shadow run): the totals of both plans, whatever the work plan says
            overview.extend(self.method_comparison_overview(chargeHours, charging_plan, comparison_plan, grid_prices))

            if self.is_solar_configured():
                overview.append("***")
                overview.append("</center>\n")
        except Exception as e:
            _LOGGER.error(f"Failed to create work overview: {e} {type(e)}")
            _LOGGER.error(f"work_overview: {work_overview}")
            _LOGGER.error(f"charging_plan:\n{pformat(charging_plan, width=200, compact=True)}")
            _LOGGER.error(f"chargeHours:\n{pformat(chargeHours, width=200, compact=True)}")

        try:
            if self.is_solar_configured():
                overview.append("<center>\n")

                if solar_over_production:
                    overview.append(f"## 🌞 {self.t('ui.cheap_grid_charge_hours.solar_production_title')} ##")

                    overview.append(f"| {self.t('ui.common.time')} |  |  |  | % |  | kWh |")
                    overview.append("|---|---:|:---|---:|---:|---|---:|")

                    for d in solar_over_production.values():
                        d['day'] = f"**{d['day']}**" if d['day'] else ""
                        d['date'] = f"**{d['date']}**" if d['date'] else ""
                        d['when'] = f"**{d['when']}**" if d['when'] else ""
                        d['emoji'] = f"**{emoji_text_format(d['emoji'])}**" if d['emoji'] else ""
                        d['percentage'] = f"**{round(d['percentage'], 1)}**" if d['percentage'] else "**0**"
                        d['kWh'] = f"**{round(d['kWh'], 1)}**" if d['kWh'] else "**0.0**"

                        if d['corrected']:
                            d['emoji'] = emoji_parse({'solar_corrected': True})

                        overview.append(f"| {d['day']} | {d['date']} | {d['when']} | {d['emoji']} | {d['percentage']} |  | {d['kWh']} |")
                else:
                    overview.append(f"### 🌞 {self.t('ui.cheap_grid_charge_hours.no_solar_production')} ##")

                overview.append("</center>\n")
        except Exception as e:
            _LOGGER.error(f"Failed to create solar over production overview: {e} {type(e)}")
            _LOGGER.error(f"solar_over_production: {solar_over_production}")
            _LOGGER.error(f"charging_plan:\n{pformat(charging_plan, width=200, compact=True)}")
            _LOGGER.error(f"chargeHours:\n{pformat(chargeHours, width=200, compact=True)}")

        if overview:
            overview.append("<center>\n")
            overview.append(f"##### {self.t('ui.cheap_grid_charge_hours.last_scheduled')} {self.now()} #####")
            overview.append("</center>\n")

            self.set_attr("overview", "overview", "\n".join(overview))
        else:
            self.set_attr("overview", "overview", self.t("ui.cheap_grid_charge_hours.no_data"))

        self.save_hashable_snapshot()

        return chargeHours
