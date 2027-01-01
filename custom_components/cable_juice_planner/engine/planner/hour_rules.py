"""The user's rules for the hours of the clock: the quiet hours and the hours the user chose.

* Quiet hours (switch ``quiet_hours``, from ``quiet_hours_start`` to ``quiet_hours_end``): nothing is charged from the grid. With the
  switch ``quiet_hours_charge_when_needed`` a departure the car would not be ready for may use as few of them as it takes.
* A chosen hour (``hour_choices``, the action ``choose_hours``): "charge" charges from the grid whatever the price, "no_charge"
  charges nothing from the grid whatever needs it. A choice wins over the quiet hours.

``HourRules.at`` is the one decision, asked by the plan (``add_to_charge_hours``, the one place every rule books through) and by the
live control (``_charge_if_needed``), so the two cannot disagree. What stands above both features is decided before it is asked: the
load balancing, the fail-safe, the charge limits, the kWh per charge limit and the manual charging switches.

Quiet hours are whole hours (one the times only touch is quiet): a plan with hourly prices has no smaller period. They follow the clock on the wall, so the hour that
occurs twice in the autumn is quiet both times. The chosen hours are kept in UTC, so the two are told apart, and an hour that does
not exist in the spring cannot be chosen. The plan has one period for the two (its times are naive local times).
"""
from __future__ import annotations

import datetime
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from ...const import MIN_SHORTFALL_PERCENT, SMART_DEFAULT_DEPARTURE_TIME
from ...utils.helpers import days_between, reset_time_to_hour
from ...prices.intervals import naive_timestamp

_LOGGER = logging.getLogger(__name__)

CHARGE = "charge"
SKIP = "no_charge"
AUTOMATIC = "automatic"  # takes a choice away
HOUR_CHOICES = (CHARGE, SKIP, AUTOMATIC)
QUIET = "quiet"
BLOCKED = (SKIP, QUIET)  # nothing from the grid

HOUR = datetime.timedelta(hours=1)
MAX_HOURS = 24  # chosen in one go

# what became of a chosen hour in the plan
PLANNED = "planned"
FULL = "full"
AWAY = "away"
UNPLUGGED = "unplugged"  # only told for the hour now: the plan expects a car at home to be plugged in
KWH_LIMIT = "kwh_limit"
NO_CAPACITY = "no_capacity"
CHARGING_OFF = "charging_off"
GUEST = "guest"
KEPT_FREE = "kept_free"


def clock_minutes(value) -> int | None:
    """Minutes after midnight of a time of day (or its text); None for anything else."""
    try:
        value = datetime.time.fromisoformat(value) if isinstance(value, str) else value
    except ValueError:
        return None
    return value.hour * 60 + value.minute if isinstance(value, datetime.time) else None


def quiet_window(enabled, start, end) -> tuple[int, int] | None:
    """(from, to) in whole hours, None when there are no quiet hours: switched off, the same time twice, or a time that cannot be
    read. An hour the times only touch is quiet. Never the whole day: when every hour is touched, the one they meet in is open."""
    first, last = clock_minutes(start), clock_minutes(end)
    if enabled is not True or first is None or last is None or first == last:
        return None
    begin, stop = first // 60, (last + (24 * 60 if last < first else 0) + 59) // 60
    if stop - begin >= 24:
        begin, stop = last // 60 + 1, last // 60
    return begin % 24, stop % 24


def in_window(window: tuple[int, int] | None, hour: int) -> bool:
    if window is None:
        return False
    first, last = window
    return first <= hour < last if first < last else hour >= first or hour < last


def hour_start(moment: datetime.datetime, tz: datetime.tzinfo) -> datetime.datetime:
    """The start in UTC of the clock hour an aware moment is in."""
    return moment.astimezone(tz).replace(minute=0, second=0, microsecond=0).astimezone(datetime.UTC)


def passes(hour: datetime.datetime, tz: datetime.tzinfo) -> list[datetime.datetime]:
    """The hours in UTC that a naive local time stands for: one, two for the repeated hour of the autumn, none for the hour that is
    skipped in the spring."""
    start = naive_timestamp(hour).replace(minute=0, second=0, microsecond=0)
    found = []
    for fold in (0, 1):
        moment = start.replace(tzinfo=tz, fold=fold).astimezone(datetime.UTC)
        if moment not in found and naive_timestamp(moment.astimezone(tz)) == start:
            found.append(moment)
    return found


def load_choices(saved, now: datetime.datetime) -> dict[datetime.datetime, str]:
    """The stored choices whose hour is not over: {UTC hour: choice}. What cannot be read is left out."""
    choices = {}
    for key, choice in saved.items() if isinstance(saved, dict) else ():
        try:
            hour = datetime.datetime.fromisoformat(key)
        except (TypeError, ValueError):
            continue
        if hour.tzinfo is not None and choice in (CHARGE, SKIP) and hour + HOUR > now:
            choices[hour.astimezone(datetime.UTC)] = choice
    return choices


def dump_choices(choices: Mapping[datetime.datetime, str]) -> dict[str, str]:
    return {hour.isoformat(): choice for hour, choice in sorted(choices.items())}


@dataclass(frozen=True)
class HourRules:
    """The rules as they are now. ``now`` is aware."""

    tz: datetime.tzinfo
    now: datetime.datetime
    window: tuple[int, int] | None = None
    when_needed: bool = True
    choices: Mapping[datetime.datetime, str] = field(default_factory=dict)
    _seen: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def active(self) -> bool:
        return self.window is not None or bool(self.choices)

    def quiet(self, hour: int) -> bool:
        return in_window(self.window, hour)

    def at(self, moment: datetime.datetime, needed: bool = False) -> str | None:
        """What holds at an aware moment: CHARGE, SKIP, QUIET, or None (the other rules decide). ``needed``: a departure the car
        would not be ready for asks for the hour."""
        if choice := self.choices.get(hour_start(moment, self.tz)):
            return choice
        if self.quiet(moment.astimezone(self.tz).hour) and not (needed and self.when_needed):
            return QUIET
        return None

    def planned(self, timestamp: datetime.datetime, needed: bool = False) -> str | None:
        """``at`` for a naive time of the plan. The repeated autumn hour is one period of the plan: it is charged when one of its
        hours still ahead may be, the live control keeps the other one free."""
        key = (naive_timestamp(timestamp).replace(minute=0, second=0, microsecond=0), needed)
        if key not in self._seen:
            hours = passes(timestamp, self.tz)
            verdicts = [self.at(hour, needed) for hour in [hour for hour in hours if hour + HOUR > self.now] or hours]
            self._seen[key] = CHARGE if CHARGE in verdicts else None if not verdicts or None in verdicts else verdicts[0]
        return self._seen[key]


def rules_from(setting: Callable, tz: datetime.tzinfo, now: datetime.datetime, choices: Mapping[datetime.datetime, str]) -> HourRules:
    """The rules at an aware moment. ``setting``: key -> the value of a setting entity, None when there is none."""
    window = quiet_window(setting("quiet_hours"), setting("quiet_hours_start"), setting("quiet_hours_end"))
    return HourRules(tz, now.astimezone(datetime.UTC), window, setting("quiet_hours_charge_when_needed") is not False, choices)


class PlannerHourRules:
    """The plan's side: what the rules leave of an hour, and the booking of the hours the user chose."""

    hour_choices: dict[datetime.datetime, str] = {}  # replaced, never changed in place (a shadow plan shares it)
    hour_results: dict[datetime.datetime, str] = {}  # naive hour -> what became of it in the last plan
    known_hours: frozenset = frozenset()  # the UTC hours that can be chosen, replaced by every plan (read by the entities)

    def hour_rules(self) -> HourRules:
        """The rules of this job."""
        if (rules := self._job_cache.get("hour_rules")) is None:
            tz = self._snap.tz if self._snap is not None and self._snap.tz is not None else datetime.UTC
            now = self.now()
            rules = rules_from(self.setting, tz, now if now.tzinfo is not None else now.replace(tzinfo=tz), self.hour_choices)
            self._job_cache["hour_rules"] = rules
        return rules

    def hour_rule(self, timestamp: datetime.datetime, needed: bool = False) -> str | None:
        """The rule for a time of the plan; None when the other rules decide."""
        rules = self.hour_rules()
        return rules.planned(timestamp, needed) if rules.active else None

    def grid_blocked(self, timestamp: datetime.datetime, needed: bool = False) -> bool:
        return self.hour_rule(timestamp, needed) in BLOCKED

    def open_hours(self, hours: Mapping) -> Mapping:
        """{hour: value} without the hours nothing may be charged in from the grid: waiting for a cheap one of them is in vain."""
        return {hour: value for hour, value in hours.items() if not self.grid_blocked(hour)} if self.hour_rules().active else hours

    def quiet_hours_last(self, starts: list, prices: Mapping) -> list:
        """The periods a departure may use, in the order given: the quiet ones after all others, the cheapest first."""
        if not self.hour_rules().active:
            return starts
        free = [start for start in starts if not self.grid_blocked(start)]
        quiet = [start for start in starts if self.grid_blocked(start) and not self.grid_blocked(start, needed=True)]
        return free + sorted(quiet, key=lambda start: (prices[start], start))

    def quiet_hour_not_worth_it(self, start: datetime.datetime, kwh: float) -> bool:
        """What is left for a departure is so little that it is not told as a shortfall: no quiet hour is opened for it."""
        return self.grid_blocked(start) and round(self.kwh_to_percentage(max(kwh, 0.0), include_charging_loss=True), 1) < MIN_SHORTFALL_PERCENT

    def hours_held_back(self, charging_plan: dict, start: datetime.datetime, departure: datetime.datetime) -> str | None:
        """The rule that keeps an hour at home before a departure from being charged in: SKIP, else QUIET, None when none does."""
        rules, found = self.hour_rules(), set()
        hour = reset_time_to_hour(naive_timestamp(start))
        while rules.active and hour < naive_timestamp(departure):
            rule = self.hour_rule(hour, needed=True)
            if rule in BLOCKED and not self.car_at_work(charging_plan, hour) and not self.away_on_remembered_trip(hour):
                found.add(rule)
            hour += HOUR
        return SKIP if SKIP in found else QUIET if found else None

    def chosen_hours(self, plan_day: dict) -> list[datetime.datetime]:
        """The naive hours of a day of the plan that the user chose to charge in and that are not over."""
        rules = self.hour_rules()
        hours = {naive_timestamp(hour.astimezone(rules.tz)) for hour, choice in rules.choices.items() if choice == CHARGE and hour + HOUR > rules.now}
        return sorted(hour for hour in hours if hour.date() == plan_day["start_of_day"].date())

    def chosen_hours_too_late(self, plan_day: dict) -> list[datetime.datetime]:
        """The chosen hours of a day that start when the car has left: after its work or trip departure (the last one, but a trip that
        comes before the work: its level is as high as the plan can make it), or when the driving of a day off starts (Smart: at the
        07:00 it charges to). They come too late for what is needed before that."""
        hours = self.chosen_hours(plan_day)
        if not hours:
            return hours
        departures = [plan_day[goto] for planned, goto in (("workday", "work_goto"), ("trip", "trip_goto")) if plan_day[planned] and plan_day[goto]]
        if departures:
            leaves = naive_timestamp(departures[-1] if len(departures) == 2 and departures[1] < departures[0] else max(departures))
        elif self.smart_charging_enabled():
            leaves = datetime.datetime.combine(plan_day["start_of_day"].date(), SMART_DEFAULT_DEPARTURE_TIME)
        else:
            leaves = self.day_drive_window(plan_day, None)[0]
        return [hour for hour in hours if hour >= leaves] if naive_timestamp(self.now()) < leaves else []

    def book_chosen_hours_too_late(self, ctx, day: int, drive: float, sun: float) -> None:
        """Book them after the day's other rules, or they would take the room below the max level from the charge before the car
        leaves. The drive (percent) makes room for them, and they come before the sun (percent, in the midnight level)."""
        plan_day = ctx.charging_plan[day]
        hours = self.chosen_hours_too_late(plan_day)
        if not hours:
            return
        room = {"battery_level_at_midnight": drive + sun, "battery_level_after_work": drive, "battery_level_before_work": drive}
        for level_id, percent in room.items():
            plan_day[level_id].append(-percent)
        self.book_chosen_hours(ctx, day, None, hours)
        for level_id, percent in room.items():
            plan_day[level_id].append(percent)

    def book_chosen_hours_in_time(self, ctx, day: int, trip_goto: datetime.datetime | None, hours: list[datetime.datetime]) -> float:
        """Book those that are not too late, before the day's other rules. With a trip after work the same day, the hours between the
        two leave the room the work still needs: the charge for it comes before them, but is booked after this."""
        plan_day = ctx.charging_plan[day]
        self.book_the_driving_first(ctx, day, hours)
        work = naive_timestamp(plan_day["work_goto"]) if trip_goto is not None and plan_day["workday"] else None
        between = [hour for hour in hours if hour >= work] if work is not None and naive_timestamp(self.now()) < work else []
        before_trip = self.book_chosen_hours(ctx, day, trip_goto, [hour for hour in hours if hour not in between])
        if not between:
            return before_trip
        needed = min(plan_day["work_battery_level_needed"] + self.get_min_daily_battery_level(), 100.0)
        missing = max(needed - sum(plan_day["battery_level_before_work"]), 0.0)
        levels = [plan_day[level_id] for level_id in ("battery_level_at_midnight", "battery_level_after_work")]
        for level in levels:
            level.append(missing)
        before_trip += self.book_chosen_hours(ctx, day, trip_goto, between)
        for level in levels:
            level.append(-missing)
        return before_trip

    def book_the_driving_first(self, ctx, day: int, hours: list[datetime.datetime]) -> None:
        """A chosen hour can give nothing (the load balancing, a charger that does not start). On a day off, Foresighted AI and weekly
        charging therefore book the typical distance and the minimum before them, in the cheapest hours before the first one that the plan
        would use without the choice, and the chosen hours fill up to the max level. Only what the hours after the first one have no
        room for: they are still there if it fails."""
        plan_day = ctx.charging_plan[day]
        drive_start = self.day_drive_window(plan_day, None)[0]
        weekly = self.fill_up_charging_enabled()
        first = min(hours, default=drive_start)
        if day != 0 or not plan_day["offday"] or first >= drive_start or self.now() >= drive_start or self.smart_charging_enabled():
            return
        if not weekly and plan_day["offday_battery_level_needed"] <= 0.0:
            return
        level_id = "battery_level_at_midnight"
        levels = plan_day[level_id]
        level = sum(levels) + sum(plan_day["solar_prediction"])  # as unscheduled_planner counts it
        kwh_needed = self.kwh_needed_for_charging(plan_day["offday_battery_level_needed"] + self.get_min_daily_battery_level(), level)
        too_late_after = kwh_needed - self._room_after(ctx, first, drive_start - HOUR, level)
        for start, price in self.before_the_drive_first(ctx, day, ctx.sorted_by_cheapest_price):
            asked = min(kwh_needed, too_late_after)
            if asked <= 0.01:
                break
            if not ctx.current_hour <= start <= ctx.last_charging + HOUR or self.hour_rule(start) is not None or self._away_in(ctx, plan_day, start):
                continue
            if start >= first:
                kwh_needed -= self.period_kwh_capacity(start, sum(levels))
                continue
            kwh_before, cheap = ctx.totalkWh, self.cheap_price_check(ctx.cheap_average_price, ctx.grid_prices, price)
            left, ctx.totalCost, ctx.totalkWh, added, cost = self.add_to_charge_hours(
                ctx.chargeHours, ctx.charging_plan, asked, ctx.totalCost, ctx.totalkWh, start, price, *cheap, True, sum(levels),
                check_max_charging_plan={"day": day, "what_day": day, "battery_level_id": level_id},
                max_recommended_battery_level=self.get_max_recommended_charge_limit_battery_level(), rules=["fill_up" if weekly else "typical_distance"],
            )
            kwh_needed -= asked - left
            too_late_after -= asked - left
            if added:
                self.add_charging_to_days(ctx, day, day, self.add_charging_session_to_day(ctx, start, day, level_id), added)
                plan_day["offday_total_cost"] += cost
                plan_day["offday_total_kwh"] += ctx.totalkWh - kwh_before

    def book_chosen_hours(self, ctx, day: int, trip_goto: datetime.datetime | None, hours: list[datetime.datetime]) -> float:
        """Book hours of the day the user chose, whatever the price. Those before the car leaves come before every other rule: what
        they give is in the levels the rules count from.
        Returns the percent booked before the day's trip. An hour that cannot be charged in is left out, with why in hour_results."""
        before_trip = 0.0
        plan_day = ctx.charging_plan[day]
        for hour in hours:
            starts = sorted(start for start in ctx.grid_prices if reset_time_to_hour(start) == hour) or [hour]
            results = []
            for start in starts:
                timestamp = self.change_timestamp_with_minutes(ctx.charging_plan, start)
                if self.price_period_end(start) <= max(timestamp, naive_timestamp(self.now())):
                    continue
                if self._away_in(ctx, plan_day, timestamp):
                    results.append(AWAY)
                    continue
                price = ctx.grid_prices.get(start)
                level_id, _ = self.what_battery_level(ctx, day, timestamp, price, day)
                if not level_id:
                    results.append(FULL)
                    continue
                # what a trip needs above the max level is booked already, right before it: it takes no room from an earlier hour. But
                # the live control charges to the max level in the hour: before work the car gets no more than that, so what is
                # booked after work only counts in the levels after it
                work = naive_timestamp(plan_day["work_goto"]) if level_id == "battery_level_before_work" else None
                above_max = {} if trip_goto is None else {
                    other: value["battery_level"] for other, value in ctx.chargeHours.items()
                    if isinstance(other, datetime.datetime) and "trip" in value and timestamp < other < naive_timestamp(trip_goto)
                }
                above_after_work = sum(percent for other, percent in above_max.items() if work is not None and other >= work)
                above = sum(above_max.values()) - above_after_work
                after_work = [plan_day[key] for key in ("battery_level_at_midnight", "battery_level_after_work")] if above_after_work else []
                for level in after_work:
                    level.append(-above_after_work)
                kwh_before = ctx.totalkWh
                departures = [plan_day[goto] for planned, goto in (("workday", "work_goto"), ("trip", "trip_goto")) if plan_day[planned]]
                ahead = [naive_timestamp(goto) for goto in departures if timestamp < naive_timestamp(goto)]
                _, ctx.totalCost, ctx.totalkWh, added, cost = self.add_to_charge_hours(
                    ctx.chargeHours, ctx.charging_plan, 1000.0, ctx.totalCost, ctx.totalkWh, timestamp, price, None, None, True,
                    sum(plan_day[level_id]), check_max_charging_plan={"day": day, "what_day": day, "battery_level_id": level_id},
                    max_recommended_battery_level=min(self.get_max_recommended_charge_limit_battery_level() + above, 100.0), rules=["chosen_hour"],
                    until=min(ahead, default=None),
                )
                for level in after_work:
                    level.append(above_after_work)
                if not added:
                    if timestamp in ctx.chargeHours:
                        ctx.chargeHours[timestamp]["chosen_hour"] = True  # booked in full already
                        results.append(PLANNED)
                    else:
                        results.append(self._why_not_chosen(ctx, timestamp, sum(plan_day[level_id]) - above))
                    continue
                results.append(PLANNED)
                if price is None and (ahead or plan_day["offday"]):
                    plan_day["cost_unknown"] = True  # (after the day's departures it is in no row of the day)
                if ahead:
                    self.scheduled_charging_added(ctx, day, day, timestamp, level_id, added, cost, ctx.totalkWh - kwh_before)
                else:
                    self.add_charging_to_days(ctx, day, day, self.add_charging_session_to_day(ctx, timestamp, day, level_id), added)
                    if plan_day["offday"]:
                        plan_day["offday_total_cost"] += cost
                        plan_day["offday_total_kwh"] += ctx.totalkWh - kwh_before
                if trip_goto is not None and timestamp < naive_timestamp(trip_goto):
                    before_trip += added
            if results:
                self.hour_results = {**self.hour_results, hour: PLANNED if PLANNED in results else results[0]}
        return before_trip

    def _away_in(self, ctx, plan_day: dict, timestamp: datetime.datetime) -> bool:
        """At work or on a trip. The planned trip's own hours before its departure are not away: a car still plugged in after it
        charges until the moved departure."""
        _, on_trip = self.available_for_charging_prediction(ctx.charging_plan, timestamp, ctx.trip_date_time, ctx.trip_homecoming_date_time)
        own_trip = plan_day["trip"] and timestamp < plan_day["trip_goto"]
        return self.car_at_work(ctx.charging_plan, timestamp) or self.away_on_remembered_trip(timestamp) or (on_trip and not own_trip)

    def chosen_hours_charged_in(self, ctx) -> None:
        """A chosen hour that another rule charges in (the full charge, above the max level) is not told as one that is not."""
        charged = {reset_time_to_hour(start) for start, value in ctx.chargeHours.items() if isinstance(start, datetime.datetime) and value["kWh"] > 0.0}
        self.hour_results = {hour: PLANNED if hour in charged else result for hour, result in self.hour_results.items()}

    def _why_not_chosen(self, ctx, timestamp: datetime.datetime, level: float) -> str:
        capacity = self.period_kwh_capacity(timestamp, level)
        if capacity <= 0.0:
            return NO_CAPACITY
        if self.kwh_connections is not None and self.kwh_limit_room(ctx.charging_plan, ctx.chargeHours, timestamp, 1.0) <= 0.0:
            return KWH_LIMIT
        # too little for the plan to use: because of the room in the car, or the little the hour has left (beside the forecast sun)
        return FULL if self.kwh_needed_for_charging(self.get_max_recommended_charge_limit_battery_level(), level) <= capacity else NO_CAPACITY

    def chosen_kwh_ahead(self, ctx, day: int, battery_level: float, until: datetime.datetime | None = None, needed_kwh: float = 0.0) -> float:
        """The most the hours chosen the day after `day` can give from this level: a rule that only fills up leaves the room for
        them. until: only those that start by then, and only while the hours after them could give all of needed_kwh."""
        plan_day = ctx.charging_plan.get(day + 1)
        if not plan_day or not self.hour_rules().choices:
            return 0.0
        return self._chosen_kwh(ctx, plan_day, battery_level, [
            hour for hour in self.chosen_hours(plan_day) if until is None or self._can_be_replaced(ctx, hour, until, needed_kwh, battery_level)
        ])

    def _chosen_kwh(self, ctx, plan_day: dict, battery_level: float, hours: list[datetime.datetime]) -> float:
        total = 0.0
        for hour in hours:
            if self._away_in(ctx, plan_day, hour):
                continue
            for start in sorted(start for start in ctx.grid_prices if reset_time_to_hour(start) == hour) or [hour]:
                kwh, kw = self.period_charge_capacity(start, battery_level)
                total += kwh
                battery_level += self.kwh_to_percentage(kwh, include_charging_loss=True, kw=kw)
        return total

    def _can_be_replaced(self, ctx, chosen: datetime.datetime, until: datetime.datetime, needed_kwh: float, battery_level: float) -> bool:
        """Whether the hours after a chosen one, up to the one that starts at `until`, have room for needed_kwh, should the chosen
        one give nothing (the load balancing, a charger that does not start)."""
        return self._room_after(ctx, chosen, until, battery_level) >= needed_kwh

    def _room_after(self, ctx, chosen: datetime.datetime, until: datetime.datetime, battery_level: float) -> float:
        """The kWh the hours after a chosen one can still give, up to the one that starts at `until`. Not other chosen hours: they could
        fail too."""
        room = 0.0
        for start, price in ctx.grid_prices.items():
            if not chosen + HOUR <= start < until + HOUR or price is None or self.hour_rule(start) is not None:
                continue
            plan_day = ctx.charging_plan.get(days_between(self.now(), start))
            if plan_day and not self._away_in(ctx, plan_day, start):
                room += max(self.period_kwh_capacity(start, battery_level) - ctx.chargeHours.get(start, {}).get("kWh", 0.0), 0.0)
        return room

    def chosen_percent_at_risk(self, ctx, day: int, battery_level: float, target: float) -> float:
        """The percent of a day off's level (battery_level) that comes from hours chosen today which nothing could replace before
        today's driving starts: the typical distance is bought beside them, as it was the evening before (chosen_kwh_ahead)."""
        plan_day = ctx.charging_plan[day]
        drive_start = self.day_drive_window(plan_day, None)[0]
        hours = [hour for hour in self.chosen_hours(plan_day) if hour < drive_start] if day == 0 and self.now() < drive_start else []
        booked = {
            hour: sum(value["battery_level"] for start, value in ctx.chargeHours.items() if isinstance(start, datetime.datetime) and reset_time_to_hour(start) == hour)
            for hour in hours
        }
        without = battery_level - sum(booked.values())
        needed_kwh = self.kwh_needed_for_charging(target, without)
        return sum(percent for hour, percent in booked.items() if not self._can_be_replaced(ctx, hour, drive_start - HOUR, needed_kwh, without))

    def note_known_hours(self, grid_prices: Mapping) -> None:
        """The hours that can be chosen: they have a price, are not over and are in the days of the plan."""
        rules = self.hour_rules()
        names = {reset_time_to_hour(start) for start in grid_prices}
        self.known_hours = frozenset(
            hour for name in names if 0 <= days_between(self.now(), name) <= 7 for hour in passes(name, rules.tz) if hour + HOUR > rules.now
        )

    def unpriced_kwh(self, charge_hours: Mapping) -> float:
        """The planned kWh without a known price (a chosen hour whose price is gone)."""
        return round(sum(value["kWh"] for hour, value in charge_hours.items() if isinstance(hour, datetime.datetime) and value["Price"] is None), 2)

    @staticmethod
    def price_text(value: float | None) -> str:
        """An amount with two decimals, a dash when it is not known (never 0.00)."""
        return "–" if value is None else f"{round(value, 2):.2f}"

    @staticmethod
    def total_cost_text(cost: float, kwh: float, unpriced_kwh: float) -> str:
        """The cost of a plan: a dash when none of its kWh has a known price."""
        return "–" if unpriced_kwh > 0.0 and round(kwh - unpriced_kwh, 2) <= 0.0 else f"{cost:.2f}"

    def hour_rules_overview(self, charge_hours: Mapping, charging_plan: dict) -> list[str]:
        """The lines above the plan's table: the quiet hours, the chosen hours and what became of them, and the departures they
        leave short."""
        rules, lines = self.hour_rules(), []
        if not rules.active or self.plan_disabled():
            return lines
        key = "ui.cheap_grid_charge_hours"
        if rules.window is not None:
            window = {"start": f"{rules.window[0]:02d}:00", "end": f"{rules.window[1]:02d}:00"}
            used = {reset_time_to_hour(hour) for hour, value in charge_hours.items() if isinstance(hour, datetime.datetime) and value.get("quiet_needed")}
            lines.append(f"\n🔕 {self.t(f'{key}.quiet_hours', **window)}\n")
            if used:
                lines.append(f"\n⚠️ {self.t(f'{key}.quiet_hours_used', hours=len(used))}\n")
        lines += [f"\n{self.hour_row_text(row)}\n" for row in self.hour_rows()]
        for plan_day in (value for key_, value in sorted((k, v) for k, v in charging_plan.items() if isinstance(k, int))):
            shortfall = plan_day.get("departure_shortfall")
            if shortfall and shortfall.get("reason") in BLOCKED and shortfall["missing"] >= MIN_SHORTFALL_PERCENT:
                departure = shortfall["set_departure"].strftime("%d/%m %H:%M")
                lines.append(f"\n⚠️ {self.t(f'{key}.hours_short', departure=departure, missing=round(shortfall['missing']))}\n")
        return lines

    def hour_row_text(self, row: dict) -> str:
        until = row["end"].strftime("%H:%M" if row["start"].date() == row["end"].date() else "%d/%m %H:%M")
        result = self.t(f"ui.cheap_grid_charge_hours.chosen_hours.{row['result']}")
        return f"{'👆' if row['choice'] == CHARGE else '🚫'} {row['start'].strftime('%d/%m %H:%M')}-{until}: {result}"

    def hour_rows(self) -> list[dict]:
        """The chosen hours that are not over, neighbours with the same choice joined: {start, end, choice, result}."""
        rules, rows = self.hour_rules(), []
        held = CHARGING_OFF if self.charging_is_off() else GUEST if self.charger_guest() else None
        for hour in sorted(hour for hour in rules.choices if hour + HOUR > rules.now):
            choice = rules.choices[hour]
            result = KEPT_FREE
            if choice == CHARGE:
                result = held or self.hour_results.get(naive_timestamp(hour.astimezone(rules.tz)), PLANNED)
                if result == PLANNED and hour <= rules.now and self.charger_plugged is False:
                    result = UNPLUGGED
            start, end = hour.astimezone(rules.tz), (hour + HOUR).astimezone(rules.tz)
            if rows and rows[-1]["end"] == start and (rows[-1]["choice"], rows[-1]["result"]) == (choice, result):
                rows[-1]["end"] = end
            else:
                rows.append({"start": start, "end": end, "choice": choice, "result": result})
        return rows
