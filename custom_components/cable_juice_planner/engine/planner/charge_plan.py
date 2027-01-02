"""Helpers of the charging plan: hours, limits, prices and warnings."""
from __future__ import annotations

import datetime
import logging

from ...const import MIN_SHORTFALL_PERCENT, WEEKDAYS
from ...utils.helpers import average, days_between, end_of_day, in_between, reset_time_to_hour, ultra_cheap_limit
from ...prices.intervals import hourly_price_averages, naive_timestamp, price_interval_at
from .. import temperature_efficiency

_LOGGER = logging.getLogger(__name__)
# before the homecoming from yesterday's night shift, the level may already hold the drive home (way_home_from_yesterday)
WAY_HOME_UNSURE = datetime.timedelta(hours=1)

FUNC_NAME = "cheap_grid_charge_hours"
FILL_UP_PRICE_FRACTION = 0.3  # fill up to the max level only in the cheapest 30 % of the known hours
FILL_UP_LOOK_AHEAD_TOLERANCE = 0.1  # ... and only when no hour until the end of the next day is more than 10 % cheaper
FORECAST_DRIVE_TIME = datetime.timedelta(minutes=30)  # dashboard chart only: one way to work or on a trip


class ChargePlan:
    """Helpers of the charging plan: hours, limits, prices and warnings."""

    def departure_buffer_hours(self) -> int:
        """Hours before departure: charging is done this long before a departure (2 when it is no number)."""
        buffer = self.config['ev_car']['last_charging_hour_before_departure_buffer']
        return max(int(buffer), 0) if isinstance(buffer, (float, int)) and not isinstance(buffer, bool) else 2

    def last_charging_hour(self, departure: datetime.datetime) -> datetime.datetime:
        """The last hour a departure is charged in: charging is done `last_charging_hour_before_departure_buffer`
        hours before the departure, so it is the hour that ends then (07:00 and 2 hours: the 04:00 hour, done at 05:00).

        Never before the current hour: the car is already inside the buffer, and what is missing is charged from now on
        (a window that ends before it starts would wrap around midnight in in_between() and match nearly every hour)."""
        last = reset_time_to_hour(departure - datetime.timedelta(hours=self.departure_buffer_hours())) - datetime.timedelta(hours=1)
        return max(last, self.current_hour())

    def change_timestamp_with_minutes(self, charging_plan, timestamp: datetime.datetime):
        sub_func_name = "change_timestamp_with_minutes"

        work_minute = 0
        trip_minute = 0

        try:
            what_day = days_between(self.now(), timestamp)
            if what_day < 0:
                return timestamp

            if isinstance(charging_plan[what_day]['work_last_charging'], datetime.datetime):
                if charging_plan[what_day]['work_last_charging'].hour == timestamp.hour and charging_plan[what_day]['work_last_charging'].minute != 0:
                    work_minute = max(charging_plan[what_day]['work_last_charging'].minute, work_minute)
            if isinstance(charging_plan[what_day]['work_homecoming'], datetime.datetime):
                if charging_plan[what_day]['work_homecoming'].hour == timestamp.hour and charging_plan[what_day]['work_homecoming'].minute != 0:
                    work_minute = max(charging_plan[what_day]['work_homecoming'].minute, work_minute)

            if isinstance(charging_plan[what_day]['trip_last_charging'], datetime.datetime):
                if charging_plan[what_day]['trip_last_charging'].hour == timestamp.hour and charging_plan[what_day]['trip_last_charging'].minute != 0:
                    trip_minute = max(charging_plan[what_day]['trip_last_charging'].minute, trip_minute)
            if isinstance(charging_plan[what_day]['trip_homecoming'], datetime.datetime):
                # (the date too: a trip that departs today can come home days later, and its minutes say nothing about today)
                if reset_time_to_hour(charging_plan[what_day]['trip_homecoming']) == reset_time_to_hour(timestamp) and charging_plan[what_day]['trip_homecoming'].minute != 0:
                    trip_minute = max(charging_plan[what_day]['trip_homecoming'].minute, trip_minute)
        except Exception as e:
            _LOGGER.error(f"timestamp:{timestamp} error:{e} {type(e)}")
            self.persistent_notification(
                f"Error changing timestamp with minutes timestamp:{timestamp} error:{e} {type(e)}",
                title=f"{self.title} error",
                notification_id=f"{self.name}_{FUNC_NAME}_{sub_func_name}_error"
            )

        return timestamp.replace(minute=max(work_minute, trip_minute, timestamp.minute, 0))

    @staticmethod
    def shift_window(plan_day: dict) -> tuple[datetime.datetime, datetime.datetime]:
        """(departure, homecoming) of a plan day's work. A homecoming before the departure (a night shift) is the next
        morning's."""
        start, end = plan_day['work_goto'], plan_day['work_homecoming']
        return start, end + datetime.timedelta(days=1) if end < start else end

    def shift_from_yesterday(self) -> tuple[datetime.datetime, datetime.datetime] | None:
        """(departure, homecoming) of yesterday's night shift while it is still going on and the car is away. Yesterday is
        no day of the plan. A car seen at home is not on it (no work that night) and can be charged."""
        now = self.now()
        yesterday = now.date() - datetime.timedelta(days=1)
        name = WEEKDAYS[yesterday.weekday()]
        if not self.workplan_charging_enabled() or self.switch_state(f"workday_{name}") != "on":
            return None
        departure, homecoming = self.effective_workday_times(name, yesterday)
        if departure is None or homecoming is None or homecoming >= departure:
            return None
        home = datetime.datetime.combine(now.date(), homecoming.replace(second=0))
        if now >= home or self.car_seen_home():
            return None
        return datetime.datetime.combine(yesterday, departure.replace(second=0)), home

    def way_home_from_yesterday(self, charging_plan: dict) -> tuple[float, float]:
        """(km, battery %) of the drive home still to come from yesterday's night shift, (0, 0) without one. The plan
        starts today that much lower than the battery level now, and the graph shows it. Not in the last WAY_HOME_UNSURE
        before the homecoming: the car may be driving then, and the level it reports may hold the drive already (taken
        off twice, it tells of a departure the plan can't reach, and a notice is not taken back)."""
        yesterdays = charging_plan.get('shift_from_yesterday')
        if not yesterdays or self.now() >= yesterdays[1] - WAY_HOME_UNSURE:
            return 0.0, 0.0
        departure, homecoming = yesterdays
        distance = self.get_entity_daily_distance(day_text=WEEKDAYS[departure.weekday()]) / 2
        level = self.calc_distance_to_battery_level_for(distance, departure, homecoming)
        return distance, min(level, max(self.battery_level(), 0.0))

    def level_after_way_home(self, charging_plan: dict) -> float:
        """The battery level the plan counts on: the level now, less what yesterday's night shift still has to drive."""
        return self.battery_level() - self.way_home_from_yesterday(charging_plan)[1]

    def car_at_work(self, charging_plan: dict, moment: datetime.datetime) -> bool:
        """The car is at work at moment: on the shift of that day, of the day before (it ends the next morning) or on
        yesterday's (shift_from_yesterday)."""
        yesterdays = charging_plan.get('shift_from_yesterday')
        if yesterdays and yesterdays[0] <= moment < yesterdays[1]:
            return True
        today = days_between(self.now(), moment)
        for day in (today - 1, today):
            plan_day = charging_plan.get(day) if day >= 0 else None
            if plan_day and plan_day['workday']:
                start, end = self.shift_window(plan_day)
                if start <= moment < end:
                    return True
        return False

    def available_for_charging_prediction(self, charging_plan, timestamp: datetime.datetime, trip_datetime = None, trip_homecoming_datetime = None):
        sub_func_name = "available_for_charging_prediction"

        working = False
        on_trip = False

        try:
            day = days_between(self.now(), timestamp)

            if day < 0:
                return working, on_trip

            working = self.car_at_work(charging_plan, timestamp)

            if trip_datetime:
                on_trip = in_between(timestamp, trip_datetime, trip_homecoming_datetime)
            on_trip = on_trip or self.away_on_remembered_trip(timestamp)
        except Exception as e:
            _LOGGER.error(f"timestamp:{timestamp} trip_datetime:{trip_datetime} trip_homecoming_datetime:{trip_homecoming_datetime} error:{e} {type(e)}")
            self.persistent_notification(
                f"Error checking available for charging prediction timestamp:{timestamp} trip_datetime:{trip_datetime} trip_homecoming_datetime:{trip_homecoming_datetime} error:{e} {type(e)}",
                title=f"{self.title} error",
                notification_id=f"{self.name}_{FUNC_NAME}_{sub_func_name}_error"
            )
        return working, on_trip

    def kwh_available_in_hour(self, chargeHours, hour):
        sub_func_name = "kwh_available_in_hour"

        hour_in_chargeHours = False
        kwh_available = False

        try:
            # room while 1 kWh an hour of the period's length is left: for a whole hour as it was, for a quarter a quarter
            # of it (1 kWh is more than some quarters hold, and a partly booked one could never be topped up)
            slack = (self.price_period_end(hour) - hour).total_seconds() / 3600
            kwh = self.period_kwh_capacity(hour) - slack
            if hour in chargeHours:
                hour_in_chargeHours = True
                if chargeHours[hour]['kWh'] < kwh:
                    kwh_available = True
        except Exception as e:
            _LOGGER.error(f"hour:{hour} error:{e} {type(e)}")
            self.persistent_notification(
                f"Error checking kWh available in hour:{hour} error:{e} {type(e)}",
                title=f"{self.title} error",
                notification_id=f"{self.name}_{FUNC_NAME}_{sub_func_name}_error"
            )
        return [hour_in_chargeHours, kwh_available]

    def price_period_end(self, timestamp):
        interval = price_interval_at(self.get_grid_prices(), timestamp)
        if interval is not None:
            return interval[1]
        return reset_time_to_hour(timestamp) + datetime.timedelta(hours=1)

    def period_kwh_capacity(self, timestamp, battery_level=None):
        """Charger capacity in the covered part of the price interval."""
        return self.period_charge_capacity(timestamp, battery_level)[0]

    def period_solar_kwh(self, timestamp, hours: float) -> float:
        """The forecast solar surplus in the covered part (hours) of the price period at timestamp. The days' levels have it
        already, and the charger takes it there: the grid can only give what it leaves of the charger's capacity."""
        if hours <= 0.0 or not self.solar_charging_enabled():
            return 0.0
        hour = reset_time_to_hour(timestamp)
        hour_kwh = (self.local_energy_prediction_db.get("solar_prediction_timestamps") or {}).get(hour, 0.0)
        # (the current hour's forecast is only what is left of it)
        left = (hour + datetime.timedelta(hours=1) - max(hour, naive_timestamp(self.now()))).total_seconds() / 3600
        return hour_kwh * min(hours / left, 1.0) if hour_kwh > 0.0 and left > 0.0 else 0.0

    def period_charge_capacity(self, timestamp, battery_level=None, until=None, period_end=None):
        """(kWh, kW): the kWh from the grid the covered part of a price interval has room for, up to `until` (the departure)
        when it falls inside it, and the charging power. The forecast sun of that part is not room: it charges the car too.
        period_end: the interval's end when the caller has read it already (it is not free to read)."""
        interval_end = period_end or self.price_period_end(timestamp)
        if until is not None and timestamp < until:
            interval_end = min(interval_end, until)
        start = self.charge_plan_start(timestamp)
        duration_hours = max((interval_end - start).total_seconds() / 3600, 0.0)
        base_kw = self.hour_kwh_capacity(timestamp)
        sun_kwh = self.period_solar_kwh(timestamp, duration_hours)
        if duration_hours <= 0.0 or battery_level is None:
            return max(base_kw * duration_hours - sun_kwh, 0.0), base_kw
        base_kwh = base_kw * duration_hours
        soc_end = min(
            100.0,
            battery_level + self.kwh_to_percentage(base_kwh, include_charging_loss=True, kw=base_kw),
        )
        plan_kw = self.planning_kw_capacity(timestamp, battery_level, soc_end, base_kw)
        return max(plan_kw * duration_hours - sun_kwh, 0.0), plan_kw

    def slots_for_the_charging_curve(
        self, candidates: list, charge_hours: dict, soc_start: float, soc_end: float, until: datetime.datetime | None = None,
    ) -> list:
        """The first of candidates (price periods, in the planner's order of preference) that together reach soc_end. Each
        gives what it really has left (the rest of the current period, the site's limit, the learned limit when that is
        used, less what is booked in it), from the level the ones before it on the clock reach: a count of whole hours
        would book too little."""
        chosen: list = []
        ends: dict = {}
        target = min(soc_end, 100.0) - 0.05  # (0.05: the plan rounds to hundredths)

        def gain(timestamp, level: float) -> tuple[float, float]:
            """(what the period offers at this level in kWh, the percent its free part adds)"""
            kwh, kw = self.period_charge_capacity(timestamp, level, until, period_end=ends[timestamp])
            free = max(kwh - charge_hours.get(timestamp, {}).get("kWh", 0.0), 0.0)
            return kwh, self.kwh_to_percentage(free, include_charging_loss=True, kw=kw)

        # the most the chosen periods can reach: only when that is enough are they walked through in the order of the clock
        # (every period added would otherwise walk all the others again: seconds with hundreds of them)
        at_most = soc_start
        for candidate in candidates:
            if chosen and self.grid_blocked(candidate) and target - at_most < MIN_SHORTFALL_PERCENT:
                # a quiet hour: not for a rest that is not told as a shortfall (quiet_hour_not_worth_it), and never in the place of
                # one that is chosen already
                at_most = soc_start
                for timestamp in sorted(chosen):
                    at_most += gain(timestamp, at_most)[1]
                if round(min(soc_end, 100.0) - at_most, 1) < MIN_SHORTFALL_PERCENT:
                    break
            ends[candidate] = self.price_period_end(candidate)
            offered, added = gain(candidate, soc_start)
            if offered <= 0.0:
                continue  # load balancing gives nothing in it: nothing to book
            chosen.append(candidate)
            # a period gives most at one end of the levels it is charged across (limits usually fall on the way up)
            at_most += max(added, gain(candidate, max(soc_start, min(soc_end, 100.0) - 1.0))[1])
            if at_most < target:
                continue
            level = soc_start
            for timestamp in sorted(chosen):
                level += gain(timestamp, level)[1]
            if level >= target:
                break
            at_most = level
        return chosen

    def charge_plan_start(self, timestamp):
        return max(timestamp, naive_timestamp(self.now()))

    def check_max_battery_level_allowed(self, charging_plan, day, what_day, battery_level_id, max_recommended_battery_level, battery_level_to_added, timestamp=None):
        sub_func_name = "check_max_battery_level_allowed"

        charging_sessions_id = "battery_level_before_work" if battery_level_id == "battery_level_before_work" else "battery_level_after_work"
        max_battery_level = 0.0
        try:
            if what_day > day:
                # the hour just after midnight (the +1 hour window): counts in day's midnight level
                max_battery_level = sum(charging_plan[day]['battery_level_at_midnight']) + battery_level_to_added
            for i in range(max(what_day - 1, 0), day + 1):
                if charging_sessions_id == "battery_level_before_work":
                    if i == max(what_day - 1, 0) and day > 0:
                        max_battery_level = max(
                            sum(charging_plan[i]['battery_level_at_midnight']) + battery_level_to_added,
                            max_battery_level
                            )

                    if  i >= what_day:
                        max_battery_level = max(
                            sum(charging_plan[i]['battery_level_at_midnight']) + battery_level_to_added,
                            sum(charging_plan[i]['battery_level_after_work']) + battery_level_to_added,
                            sum(charging_plan[i]['battery_level_before_work']) + battery_level_to_added,
                            max_battery_level
                            )
                elif charging_sessions_id == "battery_level_after_work":
                    if i >= what_day:
                        max_battery_level = max(
                            sum(charging_plan[i]['battery_level_at_midnight']) + battery_level_to_added,
                            sum(charging_plan[i]['battery_level_after_work']) + battery_level_to_added,
                            max_battery_level
                            )

                    if i > what_day:
                        max_battery_level = max(
                            sum(charging_plan[i]['battery_level_before_work']) + battery_level_to_added,
                            max_battery_level
                            )
            # a booking before a work day's departure, its own or a later day's: the sun counted by then takes its room too (the
            # level lists hold only the grid's part). Not above the max recommended level: the sun charges no higher
            if max_recommended_battery_level <= self.get_max_recommended_charge_limit_battery_level():
                for i in range(what_day if charging_sessions_id == "battery_level_before_work" else what_day + 1, day + 1):
                    plan_day = charging_plan[i]
                    if plan_day.get('workday') and not plan_day.get('trip') and plan_day.get('sun_before_departure', 0.0) > 0.0:
                        max_battery_level = max(max_battery_level, sum(plan_day['battery_level_before_work']) + plan_day['sun_before_departure'] + battery_level_to_added)
                # the same before an earlier trip day's departure, for a later day's booking only: the trip itself is bought
                # from the grid with the sun on top (a trip on a day without work books its hours before it as after work)
                for i in range(what_day, day):
                    plan_day = charging_plan[i]
                    departure = plan_day.get('sun_departure')
                    if not plan_day.get('trip') or departure is None or plan_day.get('sun_before_departure', 0.0) <= 0.0:
                        continue
                    if i == what_day and (timestamp is None or timestamp >= naive_timestamp(departure)):
                        continue
                    trip_first = plan_day.get('workday') and plan_day['trip_goto'] <= plan_day['work_goto']
                    level = sum(plan_day['battery_level_before_work' if trip_first else 'battery_level_after_work'])
                    max_battery_level = max(max_battery_level, level + plan_day['sun_before_departure'] + battery_level_to_added)
            if max_battery_level > max_recommended_battery_level:
                kwh_allowed = self.percentage_to_kwh(max_recommended_battery_level - max_battery_level, include_charging_loss = True)
                return kwh_allowed
        except Exception as e:
            _LOGGER.error(f"day:{day} what_day:{what_day} battery_level_id:{battery_level_id} max_recommended_battery_level:{max_recommended_battery_level} battery_level_to_added:{battery_level_to_added} max_battery_level:{max_battery_level} error:{e} {type(e)}")
            self.persistent_notification(
                f"Error checking max battery level allowed day:{day} what_day:{what_day} battery_level_id:{battery_level_id} max_recommended_battery_level:{max_recommended_battery_level} battery_level_to_added:{battery_level_to_added} max_battery_level:{max_battery_level} error:{e} {type(e)}",
                title=f"{self.title} error",
                notification_id=f"{self.name}_{FUNC_NAME}_{sub_func_name}_error"
            )

        return self.percentage_to_kwh(battery_level_to_added, include_charging_loss = True)

    def add_to_charge_hours(self, chargeHours, charging_plan, kwhNeeded, totalCost, totalkWh, hour, price, very_cheap_price, ultra_cheap_price, kwh_available, battery_level = None, check_max_charging_plan = None, max_recommended_battery_level = None, rules = None, until = None, departure_needs_it = False):
        """price: None is a price that is not known (only an hour the user chose is booked without one): its cost is None too, and
        it is not in the totals. departure_needs_it: a departure is short of charging without the quiet hours."""
        sub_func_name = "add_to_charge_hours"

        if self.plan_disabled():  # Always charge and Do not charge: nothing is planned, whatever rule asks
            return [kwhNeeded, totalCost, totalkWh, 0.0, 0.0]

        if self.grid_blocked(hour, departure_needs_it):  # a quiet hour, or one the user left out (hour_rules.py)
            return [kwhNeeded, totalCost, totalkWh, 0.0, 0.0]

        # a copy: the price rules of this hour must not stick to the caller's list
        rules = list(rules or [])

        min_charging_kwh_cron = 0.0
        min_charging_kwh_ev = 0.0

        try:
            min_charging_kwh_cron = self.config['cron_interval'] / 60 * self.max_kwh_charging / 2
        except:
            pass

        try:
            min_charging_kwh_ev = self.config['ev_car']['battery_size'] / 100 / 2
        except:
            pass

        battery_level_added, cost = False, 0.0  # what an hour that fails gives: the handler below returns them
        try:
            # battery_level has what is booked in the hour already: the learned power is that of the whole hour, from the level it starts at
            start_level = battery_level
            if battery_level and hour in chargeHours:
                start_level = max(battery_level - chargeHours[hour]['battery_level'], 0.0)
            kwh, hour_kw = self.period_charge_capacity(hour, start_level, until)
            min_charging_kwh = max(min(min_charging_kwh_cron, min_charging_kwh_ev), 0.2)
            # the charging loss at this hour's power (measured model); kwhNeeded is at the
            # default loss, so the same battery level takes kwh_ratio times the kWh this hour
            if self.soc_power_learning_enabled():
                min_charging_kwh_cron = self.config["cron_interval"] / 60 * hour_kw / 2
                min_charging_kwh = max(min(min_charging_kwh_cron, min_charging_kwh_ev), 0.2)
            kwh_ratio = (1 + self.charging_loss_factor(hour_kw)) / (1 + self.charging_loss_factor())

            price = None if price is None else float(price)
            kwhNeeded = float(kwhNeeded)

            if hour in chargeHours:
                # always, whatever the check of the room said (it answers False when it fails): never on top of what is booked.
                # Before the max level below: battery_level has what is booked in the hour already, so only the free part of the
                # hour counts on top of it
                kwh -= chargeHours[hour]['kWh']

            if battery_level:
                if max_recommended_battery_level is None:
                    max_recommended_battery_level = self.get_max_recommended_charge_limit_battery_level()

                battery_level_diff = round(max_recommended_battery_level - (battery_level + self.kwh_to_percentage(kwh, include_charging_loss = True, kw = hour_kw)),2)
                kwh_diff = round(self.percentage_to_kwh(battery_level_diff, include_charging_loss = True, kw = hour_kw),2)
                if kwh_diff < 0.0:
                    kwh = max(kwh + kwh_diff, 0.0)

            if check_max_charging_plan and check_max_charging_plan['day'] is not None:
                kwh_allowed = self.check_max_battery_level_allowed(charging_plan, check_max_charging_plan['day'], check_max_charging_plan['what_day'], check_max_charging_plan['battery_level_id'], max_recommended_battery_level, self.kwh_to_percentage(kwh, include_charging_loss = True, kw = hour_kw), timestamp=hour)
                kwh = (kwh + kwh_allowed * kwh_ratio) if kwh_allowed < 0.0 else kwh_allowed * kwh_ratio

            if self.soc_power_learning_enabled():
                min_charging_kwh = min(min_charging_kwh, max(kwh, 0.0) / 2)

            enough = kwh > min_charging_kwh
            if enough and self.kwh_connections is not None:
                # the kWh per charge limit: what is left of it, or nothing (kwh_limit.py)
                asked = min(kwh, kwhNeeded * kwh_ratio)
                room = self.kwh_limit_room(charging_plan, chargeHours, hour, asked)
                if room < asked:
                    kwh = room
                    enough = kwh > 0.0

            if hour not in chargeHours and round(min(kwh, kwhNeeded * kwh_ratio), 2) <= 0.0:
                # less than a hundredth of a kWh (the learned power has no other minimum) is no planned hour: the live control
                # charges at full power in every one. Another hour may take it
                enough = False

            if enough:
                if hour not in chargeHours:
                    chargeHours[hour] = {
                        "Cost": None if price is None else 0.0,
                        "kWh": 0.0,
                        "battery_level": 0.0,
                        "Price": None if price is None else round(price, 2),
                        "ChargingAmps": self.hour_charging_amps(hour)
                    }
                    if departure_needs_it and self.grid_blocked(hour):
                        chargeHours[hour]["quiet_needed"] = True  # the live control charges in it (hour_choices.py)

                if (kwhNeeded * kwh_ratio - kwh) < 0.0:
                    kwh = kwhNeeded * kwh_ratio
                    kwhNeeded = 0.0
                else:
                    kwhNeeded = round(kwhNeeded - kwh / kwh_ratio, 2)

                cost = 0.0 if price is None else kwh * price
                totalCost = totalCost + cost
                battery_level_added = self.kwh_to_percentage(kwh, include_charging_loss = True, kw = hour_kw)

                if chargeHours[hour]['Cost'] is not None:
                    chargeHours[hour]['Cost'] = round(chargeHours[hour]['Cost'] + cost, 2)
                chargeHours[hour]['kWh'] = round(chargeHours[hour]['kWh'] + kwh, 2)
                chargeHours[hour]['battery_level'] = round(chargeHours[hour]['battery_level'] + battery_level_added, 2)
                totalkWh = round(totalkWh + kwh, 2)

                if ultra_cheap_price:
                    rules.append("half_min_avg_price")
                elif very_cheap_price:
                    rules.append("under_min_avg_price")

                if rules == []:
                    rules.append("no_rule")

                for rule in rules:
                    if rule not in chargeHours[hour]:
                        chargeHours[hour][rule] = True

                if not self.is_shadow:  # a shadow plan (the comparison) does not repeat the live plan's log
                    _LOGGER.info(f"Adding {hour} {price} valuta/kWh {chargeHours[hour]['battery_level']}% {chargeHours[hour]['kWh']}kWh with keys {rules}")
        except Exception as e:
            _LOGGER.error(f"Error adding to charge hours kwhNeeded:{kwhNeeded} totalCost:{totalCost} totalkWh:{totalkWh} hour:{hour} price:{price} very_cheap_price:{very_cheap_price} ultra_cheap_price:{ultra_cheap_price} kwh_available:{kwh_available} battery_level:{battery_level} check_max_charging_plan:{check_max_charging_plan} max_recommended_battery_level:{max_recommended_battery_level} rules:{rules} error:{e} {type(e)}")
            self.persistent_notification(
                f"Error adding to charge hours kwhNeeded:{kwhNeeded} totalCost:{totalCost} totalkWh:{totalkWh} hour:{hour} price:{price} very_cheap_price:{very_cheap_price} ultra_cheap_price:{ultra_cheap_price} kwh_available:{kwh_available} battery_level:{battery_level} check_max_charging_plan:{check_max_charging_plan} max_recommended_battery_level:{max_recommended_battery_level} rules:{rules} error:{e} {type(e)}",
                title=f"{self.title} error",
                notification_id=f"{self.name}_{FUNC_NAME}_{sub_func_name}_error"
            )

        return [kwhNeeded, totalCost, totalkWh, battery_level_added, cost]

    def fill_up_price_limit(self, fill_up_price_limits, grid_prices):
        """Fill up above the floor only in the cheapest FILL_UP_PRICE_FRACTION of the known hours."""
        if not fill_up_price_limits:
            prices = sorted(self.open_hours(hourly_price_averages(grid_prices)).values())
            fill_up_price_limits.append(prices[max(int(len(prices) * FILL_UP_PRICE_FRACTION) - 1, 0)] if prices else 0.0)
        return fill_up_price_limits[0]

    def fill_up_cheap_enough(self, fill_up_price_limits, grid_prices, timestamp, price):
        """A cheap hour for filling up. The planner goes day by day, so when a cheaper hour
        comes before the end of the next day (any time of day), the next day fills up instead."""
        if price > self.fill_up_price_limit(fill_up_price_limits, grid_prices):
            return False
        hour = reset_time_to_hour(timestamp)
        horizon = end_of_day(hour) + datetime.timedelta(days=1)
        ahead = [p for t, p in self.open_hours(hourly_price_averages(grid_prices)).items() if hour < t <= horizon]
        if not ahead:
            return True
        cheapest = min(ahead)
        # (of its size: 10 % "over" a price below 0 is towards 0, not further below it)
        return price <= cheapest + abs(cheapest) * FILL_UP_LOOK_AHEAD_TOLERANCE

    def cheap_price_check(self, cheap_average_price, grid_prices, price):

        very_cheap_price = False
        ultra_cheap_price = False

        try:
            if not cheap_average_price:
                hourly_prices = hourly_price_averages(grid_prices)
                lowest_values = sorted(hourly_prices.values())[:self.config['database']['kwh_avg_prices_db_data_to_save']]
                cheap_average_price.append(round(average(lowest_values), 3))
            average_price = cheap_average_price[0]
            if round(price, 3) <= average_price:
                very_cheap_price = True
            if round(price, 3) <= ultra_cheap_limit(average_price):
                ultra_cheap_price = True
        except Exception as e:
            minimums = self.kwh_avg_prices_db.get('min')
            if not isinstance(minimums, list) or len(minimums) < 1:
                _LOGGER.error(f"Missing min in self.kwh_avg_prices_db or not a list or len < 1: {self.kwh_avg_prices_db}")
                return [False, False]

            _LOGGER.warning(f"Using local low prices to calc very/ultra cheap price: {e} {type(e)}")
            # the saved low prices are without the refund, like price
            forecast_price = round(self.get_price_forecast_value(minimums), 3)
            if round(price, 3) <= forecast_price:
                very_cheap_price = True
            if round(price, 3) <= ultra_cheap_limit(forecast_price):
                ultra_cheap_price = True

        return [very_cheap_price, ultra_cheap_price]

    def charging_plan_warnings_add(self, charging_plan_warnings, plan, warning):

        if plan not in charging_plan_warnings:
            charging_plan_warnings[plan] = []
        charging_plan_warnings[plan].append(warning)

    def charge_plan_end(self, timestamp, kwh):
        period_end = self.price_period_end(timestamp)
        capacity = self.hour_kwh_capacity(timestamp)
        start = self.charge_plan_start(timestamp)
        # the kWh are from the grid: beside them the sun charges the car, and the charger runs that much longer
        hours = (period_end - start).total_seconds() / 3600
        sun = self.period_solar_kwh(timestamp, hours) if hours > 0.0 else 0.0
        if sun > 0.0:
            if kwh >= capacity * hours - sun - 0.01:  # all the grid's room: the whole period (the kWh are rounded)
                return period_end
            capacity -= sun / hours
        if capacity <= 0.0:
            return period_end
        return min(start + datetime.timedelta(hours=kwh / capacity), period_end)

    @staticmethod
    def day_drive_window(plan_day, now) -> tuple:
        """(start, end) of a day's spread driving (the typical daily distance) for its km/kWh at the forecast
        temperature: the daytime driving hours, today only what is left of them; the same window in the plan and in the
        planned driving (which spreads the km from its start to the end of the day)."""
        return temperature_efficiency.day_drive_window(plan_day["start_of_day"], now)

    def day_drive_left(self, plan_day, now) -> float:
        """The part (1..0) of a day's spread driving still to come at now. All of it until the driving starts (06:00): at night
        nothing is driven yet, so the plan made after midnight asks for the same as the one of the evening before. Half of it at
        noon and then evenly to nothing at the end of the day, as if spread over all 24 hours: a car home again has mostly driven
        already, and what the plan still counts of it is bought in the day's dear hours and taken from tomorrow's departure. No
        jump anywhere. By the clock, as the driving hours are: a night the clock changes in makes no difference."""
        midnight, end = plan_day["start_of_day"], plan_day["end_of_day"]
        start, noon = self.day_drive_window(plan_day, None)[0], midnight.replace(hour=12)
        if now >= noon:
            return max((end - now) / (end - midnight), 0.0)
        at_noon = (end - noon) / (end - midnight)
        return min(1.0 - (1.0 - at_noon) * ((now - start) / (noon - start)), 1.0)

    @staticmethod
    def trip_drive_window(plan_day) -> tuple:
        """(start, end) of a planned trip: departure to homecoming, without a homecoming to the end of the departure day."""
        return plan_day["trip_goto"], plan_day["trip_homecoming"] or end_of_day(plan_day["trip_goto"])

    @staticmethod
    def expected_departure(as_set: datetime.datetime, goto: datetime.datetime, now: datetime.datetime) -> datetime.datetime:
        """When the graph has the car leave: as set, but for a car still plugged in after it the moved departure (goto)."""
        return goto if as_set <= now < goto else as_set

    def drives_typical_distance(self, plan_day, day_text, trip_date_time, trip_homecoming_date_time) -> bool:
        """Whether the plan drives the typical daily distance on this day: a day without work or trip, in every charging method.
        Not a work plan day, also when its departure has passed and the car is home (the work drove it: today is not a day
        without work from the afternoon on), and not a day the car is away on a trip (planned, from the departure to the
        homecoming, or remembered), which has its own level."""
        if plan_day["workday"]:
            return False
        if self.workplan_charging_enabled() and self.switch_state(f"workday_{day_text}") == "on":
            return False
        start, end = plan_day["start_of_day"], plan_day["end_of_day"]
        if trip_date_time and trip_homecoming_date_time and trip_date_time < end and trip_homecoming_date_time > start:
            return False
        away = self.trip_away
        return not (away and away["departure"] < end and away["homecoming"] > start and self.away_on_remembered_trip(max(away["departure"], start)))

    def planned_driving(self, charging_plan, now):
        """The driving of every active rule for the dashboard chart, for the bars and the battery
        level alike, added up when more are active the same day: the typical daily
        distance of the days without work spread from 06:00 to the end of the day (today only the part that is left), the work plan and the
        trip from departure to homecoming (a trip set as a battery level is shown as the
        distance of that level)."""
        trip_range = self.get_trip_range()
        driving = []
        if yesterdays := charging_plan.get("shift_from_yesterday"):
            distance, level = self.way_home_from_yesterday(charging_plan)
            driving.append({"start": yesterdays[0], "end": yesterdays[1], "km": distance, "battery_level": level, "away": True, "spread": False})
        for day in sorted(key for key in charging_plan if isinstance(key, int)):
            plan_day = charging_plan[day]
            start, end = max(self.day_drive_window(plan_day, None)[0], now), plan_day["end_of_day"]
            # (the days the plan drives it on: not a work day, which is driven by its own distance, and not a trip's)
            typical_distance = self.get_entity_daily_distance(day_text=plan_day["day_text"], day_off=True) if plan_day["offday"] else 0.0
            if typical_distance > 0.0 and end > start:
                part = self.day_drive_left(plan_day, now)  # what the plan counts on, so the graph has the plan's level at 06:00
                # the km/kWh of the driving hours (the same window as the plan's)
                level = self.calc_distance_to_battery_level_for(typical_distance, *self.day_drive_window(plan_day, now))
                driving.append({"start": start, "end": end, "km": typical_distance * part,
                                "battery_level": level * part, "away": False, "spread": True})
            if plan_day["workday"]:
                departure, homecoming = plan_day["work_departure"] or plan_day["work_goto"], plan_day["work_homecoming"]
                if homecoming < departure:
                    homecoming += datetime.timedelta(days=1)  # a night shift: home the next morning
                if not plan_day["work_away"]:
                    departure = self.expected_departure(departure, plan_day["work_goto"], now)
                driving.append({"start": departure, "end": homecoming, "km": plan_day["work_range_needed"],
                                "battery_level": plan_day["work_battery_level_needed"], "away": plan_day["work_away"], "spread": False})
            if plan_day["trip"]:
                used = max(plan_day["trip_battery_level_needed"] + plan_day["trip_battery_level_above_max"] - self.get_min_trip_battery_level(), 0.0)
                departure = self.expected_departure(plan_day["trip_departure"] or plan_day["trip_goto"], plan_day["trip_goto"], now)
                driving.append({"start": departure, "end": plan_day["trip_homecoming"] or end_of_day(plan_day["trip_goto"]),
                                "km": trip_range or self.calc_battery_level_to_distance_for(used, *self.trip_drive_window(plan_day)), "battery_level": used, "away": False, "spread": False})
        return driving

    def battery_forecast_flow(self, charging_plan, chargeHours, now, driving):
        """The expected battery level for the dashboard chart: a point every hour (and where a
        change starts or ends) from the current level, the planned charging over each hour's
        charging time, the solar prediction over the daylight at home (a day with a departure:
        in its forecast hours, as much before the departure as the plan counts there), and the
        driving: half on the way out and half on the way home (all on the way home when the car
        is already away), a day without departure time spread over the day."""
        days = [charging_plan[day] for day in sorted(key for key in charging_plan if isinstance(key, int))]
        horizon = max(plan_day["end_of_day"] for plan_day in days)
        changes = []  # (start, end, percentage) spread evenly from start to end

        def add(start, end, percentage):
            start = max(start, now)
            if percentage and end > start and start < horizon:  # (the last night shift comes home after the graph)
                changes.append((start, min(end, horizon), percentage))

        def drive(goto, homecoming, percentage, away=False):
            if percentage <= 0.0:
                return
            drive_time = min(FORECAST_DRIVE_TIME, max(homecoming - goto, datetime.timedelta(minutes=2)) / 2)
            if not away:
                # already gone: the way out is in the current battery level
                if goto > now:
                    add(goto, goto + drive_time, -percentage / 2)
                percentage /= 2
            add(homecoming - drive_time, homecoming, -percentage)

        for timestamp, value in chargeHours.items():
            if not isinstance(timestamp, datetime.datetime):
                continue
            end = self.charge_plan_end(timestamp, value["kWh"])
            if end <= now:
                # this hour's charging takes longer than planned: the rest of the hour
                end = reset_time_to_hour(timestamp) + datetime.timedelta(hours=1)
            add(timestamp, end, value["battery_level"])

        away = []
        for planned in driving:
            if planned["spread"]:
                add(planned["start"], planned["end"], -planned["battery_level"])
            else:
                drive(planned["start"], planned["end"], planned["battery_level"], planned["away"])
                away.append((planned["start"], planned["end"]))

        if self.solar_charging_enabled():
            hourly = self.local_energy_prediction_db.get("solar_prediction_timestamps") or {}
            for plan_day in days:
                solar = sum(plan_day["solar_prediction"])
                date = plan_day["start_of_day"].date()
                hours = {hour: kwh for hour, kwh in hourly.items() if hour.date() == date and kwh > 0.0}
                if solar > 0.0 and hours and plan_day.get("sun_departure") is not None:
                    departure = naive_timestamp(plan_day["sun_departure"])
                    before = min(max(plan_day["sun_before_departure"], 0.0), solar)
                    later = [hour for hour in hours if hour >= departure]
                    # (the forecast may still hold the hours at work, in the last hours before the departure)
                    later = [hour for hour in later if not any(start <= hour < end for start, end in away)] or later
                    for part, group in ((before, [hour for hour in hours if hour < departure]), (solar - before, later)):
                        total = sum(hours[hour] for hour in group)
                        for hour in group:
                            add(hour, hour + datetime.timedelta(hours=1), part * hours[hour] / total)
                    continue
                sun_events = self.get_sun_events(plan_day["start_of_day"])
                if solar <= 0.0 or not sun_events["sunrise"] or not sun_events["sunset"]:
                    continue
                home = [(max(sun_events["sunrise"], now), sun_events["sunset"])]
                for away_start, away_end in away:
                    home = [part for start, end in home for part in ((start, min(end, away_start)), (max(start, away_end), end))]
                home = [(start, end) for start, end in home if end > start]
                daylight = sum((end - start for start, end in home), datetime.timedelta())
                for start, end in home:
                    add(start, end, solar * ((end - start) / daylight))

        times = {now, horizon}
        hour = reset_time_to_hour(now) + datetime.timedelta(hours=1)
        while hour < horizon:
            times.add(hour)
            hour += datetime.timedelta(hours=1)
        times.update(time for start, end, _ in changes for time in (start, end))

        start_level = self.battery_level()
        flow = []
        for time in sorted(times):
            level = start_level + sum(percentage * min(max((time - start) / (end - start), 0.0), 1.0) for start, end, percentage in changes)
            flow.append({"time": time.isoformat(), "battery_level": round(min(max(level, 0.0), 100.0), 1)})
        return flow
