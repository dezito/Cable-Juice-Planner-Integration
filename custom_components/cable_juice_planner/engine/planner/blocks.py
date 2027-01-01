"""Fewer charging blocks: a finished plan whose charging is collected in fewer, longer blocks (ev_car.fewer_starts_max_cost).

The rules book the cheapest price periods one by one, so with quarter-hour prices a night's charge is often three to five short
ones, and the charger and the car start each time. With the setting on (0 is off: this module then does nothing) the plan moves
charging between the periods of the charge that is next, so it starts fewer times, as long as it costs no more than the setting.

What is moved, and what never is:
- Only the percent the rules have booked, and all of them: the level at the departure is the plan's own. Only until the next time
  the car leaves (``connection_ends``, as the kWh per charge limit): what is planned after it is planned again when it is near.
- Only between periods with a published price, that the car is home in, that are no quiet or left out hours, and that the charger and the site
  have room in (``period_charge_capacity``: the main fuse, the other cars' reservations, the charger's least current). Not into the hours before
  the departure that are kept free, unless the plan uses them already.
- Not what the user chose (a chosen hour), a quiet hour opened for a need, a full charge for the battery's health, the part of a trip
  above the max level, or an hour with forecast sun. No charge is moved to before such a sun hour, as it would take the sun's room.
- A charge is only put off while the battery holds the daily minimum and what is left of today's driving.
- A charge that is going on goes on for free: it costs no start, and is never stopped for the sake of fewer starts.

The extra cost is counted over the whole charge, not per plan: a plan is made again every few minutes from a new level, and would else
find the same amount to spend each time. ``blocks_ledger`` holds what the moves have cost so far: each plan leaves what the rules had
booked and what was made of it, and the next one sees what of both was charged since, and what the difference between them costs or saves
in the rules' new booking. What the rules themselves pay (a dear hour for the daily minimum, a new price, a chosen hour) is not in it. It is
kept over a restart, and past the departure for as long as the car stays plugged in.

The rules also book hours for being cheap, whatever the level is. Such a charge that was moved ahead they book once more, and one that was
put off they can forget. So the ledger follows the level the rules end the charge at: when it has moved by more than MAX_DRIFT where the
plan was not the rules' own, nothing more is moved that way for the rest of the charge. Only what was moved can have done that, so a change
is not counted when something the rules plan by has changed too (``_block_inputs``; not the forecasts, which are new every hour). A block that is charging then is still charged to its end
(``goes_on``), so the cheap hours within it can be charged extra: a stop would cost the start that the block was to save. That it was begun by
the moves is in the ledger ("begun"), as the plan can be made again at any moment. New forecast sun ends it after the period that is charging.
"""
from __future__ import annotations

import datetime
import logging
import math
import zlib
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any

from ...const import CHARGER_CHARGING_STATUS
from ...prices.intervals import naive_timestamp, price_intervals
from ...utils.helpers import reset_time_to_hour
from .kwh_limit import MIN_ROOM_KWH, connection_ends

_LOGGER = logging.getLogger(__name__)

FULL = 0.97  # a period booked this far is charged to its end (the plan rounds): the next one goes on without a start
MIN_PERCENT = 0.05
STEPS = 80  # the search keeps one plan per this part of what is to be charged
MIN_KWH = 0.01  # the plan's hours are in hundredths: less than this is rounding, not a rest to charge
MAX_DRIFT = 1.0  # percent the moves may have changed the level the rules end the charge at (the module text)
PRICE_MARKS = ("half_min_avg_price", "under_min_avg_price")  # ultra and very cheap: of the period's own price, not of what the charging is for
# the settings the rules plan by (a prefix ends with _). Not the battery level: the engine writes it itself while it charges
PLAN_SETTINGS = (
    "calculate_charging_loss", "charging_method", "cheap_grid_charging", "completed_battery_level", "estimated_total_range",
    "ev_charge_after_powerwall_battery_level", "forecast_type", "full_charge_recommended", "learn_departure_time",
    "learn_driving_distance", "learn_soc_charge_power",
    "max_recommended_charge_limit_battery_level", "min_charge_limit_battery_level", "min_daily_battery_level", "min_trip_battery_level",
    "offday_driving", "powerwall_discharge_above_needed", "price_forecast_correction", "quiet_hours", "quiet_hours_", "solar_charging",
    "temperature_efficiency", "trip_charge_procent", "trip_date_time", "trip_homecoming_date_time", "trip_range_needed", "typical_daily_distance",
    "ultra_cheap_grid_charging_max_battery_level", "use_measured_charging_loss", "very_cheap_grid_charging_max_battery_level", "workday_",
    "workplan_charging",
)
KEPT_RULES = ("chosen_hour", "quiet_needed", "battery_health")  # bookings that stay where they are


@dataclass
class Period:
    """A price period of the charge that is next."""

    start: datetime.datetime  # the key it is booked with
    end: datetime.datetime
    price: float
    free: bool  # charging may be moved into it
    booked: float  # percent of the battery
    booked_kwh: float
    pinned: bool  # what is booked stays
    room: Callable[[float], tuple[float, float]]  # level -> (percent, kWh) the whole period gives
    least: float = -math.inf  # the percent charged by its end must be at least this ...
    most: float = math.inf  # ... and at most this
    sun: bool = False  # not free only for its forecast sun


def count_starts(periods: list[Period], booked: list[float], level: float, running: bool) -> int:
    """How many times the charger starts for these bookings (percent per period)."""
    starts, on, end = 0, running, None
    for period, percent in zip(periods, booked):
        on = on and (end is None or end == period.start)
        if percent > 0.0:
            starts += not on
            on = percent >= period.room(level)[0] * FULL
            level += percent
        else:
            on = False
        end = period.end
    return starts


def cheapest_cost(periods: list[Period], percent: float, level: float) -> float:
    """What the percent cost in the cheapest periods the charging can be moved between, however many starts it takes. What they do not hold
    costs the dearest price."""
    cost, unit = 0.0, 0.0
    for period in sorted((p for p in periods if not p.pinned and (p.free or p.booked > 0.0)), key=lambda p: (p.price, p.start)):
        if percent <= 0.0:
            break
        room, kwh = period.room(level)
        if room <= 0.0:
            continue
        taken = min(room, percent)
        unit = kwh / room * period.price
        cost += taken * unit
        percent -= taken
    return cost + max(percent, 0.0) * unit


def fewest_blocks(periods: list[Period], level: float, running: bool, most_cost: float, below: int, least_kwh: float = 0.0) -> list[float] | None:
    """The percent per period with the fewest starts (less than `below`) that costs no more than most_cost, the cheapest of them. None when
    there is none. Every period but the last one of a block is charged full; all the rest goes in the last one.
    least_kwh: a period with no more room than this is not used, and no start is made for less (the rules' own bound). What is going on goes on."""
    # few starts first: there are far fewer such plans to look through
    most = 1
    while most < below - 1:
        booked = _fewest_blocks(periods, level, running, most_cost, most + 1, least_kwh)
        if booked is not None:
            return booked
        most *= 2
    return _fewest_blocks(periods, level, running, most_cost, below, least_kwh)


def _fewest_blocks(periods: list[Period], level: float, running: bool, most_cost: float, below: int, least_kwh: float) -> list[float] | None:
    need = sum(period.booked for period in periods if not period.pinned)
    step = max(need / STEPS, 0.01)
    # what a rest costs at least in the periods still ahead: a plan that gets too dear with it is dropped at once
    ahead = []
    for index, period in enumerate(periods):
        room, kwh = period.room(level) if period.free else (0.0, 0.0)
        if room > 0.0:
            ahead.append((kwh / room * period.price, index, room))
    ahead.sort()
    # (starts, charging at the end of the last period) -> {rest in steps: (cost, rest, bookings as a linked list)}
    states: dict[tuple[int, bool], dict[int, tuple]] = {(0, running): {math.ceil(need / step): (0.0, need, None)}}
    pinned, end = 0.0, None
    for index, period in enumerate(periods):
        after: dict[tuple[int, bool], dict[int, tuple]] = {}
        if period.free:
            ahead = [part for part in ahead if part[1] != index]
        filled, paid = [0.0], [0.0]
        for unit, _, room in ahead:
            filled.append(filled[-1] + room)
            paid.append(paid[-1] + room * unit)
            if filled[-1] >= need:
                break

        def at_least(rest: float) -> float:
            part = min(bisect_left(filled, rest), len(filled) - 1)
            unit = ahead[part - 1][0] if part else 0.0
            return paid[part] + (rest - filled[part]) * unit

        def keep(starts: int, on: bool, cost: float, rest: float, path) -> None:
            if starts >= below or (rest > 0.0 and cost + at_least(rest) > most_cost + 1e-9):
                return
            charged = need - rest
            if charged < period.least - MIN_PERCENT or charged > period.most + MIN_PERCENT:
                return
            best = after.setdefault((starts, on), {})
            key = math.ceil(rest / step)  # (0 only for a plan that is done)
            if key not in best or cost < best[key][0] - 1e-9:
                best[key] = (cost, rest, path)

        for (starts, on), plans in states.items():
            on = on and (end is None or end == period.start)
            for cost, rest, path in plans.values():
                now = level + need - rest + pinned
                if period.pinned and period.booked > 0.0:
                    keep(starts + (not on), period.booked >= period.room(now)[0] * FULL, cost, rest, path)
                    continue
                if period.free and rest > 0.0:
                    room, kwh = period.room(now)
                    if room > 0.0 and (kwh > least_kwh or (on and index == 0)):
                        taken = rest if (rest - room) * kwh / room < MIN_KWH else room
                        if on or taken * kwh / room > least_kwh:
                            keep(starts + (not on), taken >= room * FULL, cost + taken * kwh / room * period.price, rest - taken, (path, index, taken))
                keep(starts, False, cost, rest, path)
        # a plan that is dearer than one as far with no more starts is of no use. One that is charging goes on for free, so it counts for both, but
        # at the same price the one that stopped is kept: it has charged earlier
        cheapest: dict[tuple[bool, int], float] = {}
        states, end = {}, period.end
        for (starts, on), plans in sorted(after.items(), key=lambda state: (state[0][0], not state[0][1])):
            left = {}
            for key, plan in plans.items():
                if plan[0] >= cheapest.get((on, key), math.inf):
                    continue
                left[key] = plan
                cheapest[on, key] = plan[0]
                if on:
                    cheapest[False, key] = min(plan[0] + 1e-9, cheapest.get((False, key), math.inf))
            if left:
                states[starts, on] = left
        if period.pinned:
            pinned += period.booked
    done = [
        (starts, round(cost, 6), on, path) for (starts, on), plans in states.items() for cost, rest, path in plans.values() if rest <= 0.0 and cost <= most_cost
    ]
    if not done:
        return None
    *_, path = min(done, key=lambda plan: plan[:3])  # (at the same price the one that is done first)
    booked = [period.booked if period.pinned else 0.0 for period in periods]
    while path is not None:
        path, index, taken = path
        booked[index] += taken
    return booked


def goes_on(periods: list[Period], block: list[float], level: float, most_cost: float, most: list[float]) -> list[float] | None:
    """The rules' bookings with the block that is charging now charged to its end, and as much less later: where the search finds nothing,
    as it only books whole periods. Never below the level of the rules' plan. most: what may be charged by the end of each period (the
    sun's room, the max level): a block that does not keep to it, or costs more than most_cost, ends after the period that is
    charging. That one is never broken off: it is at most one price period."""
    before = [0.0 if period.pinned else period.booked for period in periods]
    starts = count_starts(periods, [period.booked for period in periods], level, True)
    for part, kept in ((block, True), (block[:1], True), (block[:1], False)):
        plans = []
        for dearest in (False, True):  # the last ones less, or the dearest ones
            booked = [max(percent, going_on) for percent, going_on in zip_longest(before, part, fillvalue=0.0)]
            over, fits = sum(booked) - sum(before), True

            def less(indices, percent: float) -> float:
                """Take the percent off these periods; what they do not have of it."""
                for index in indices:
                    taken = min(booked[index], percent)
                    booked[index], percent = booked[index] - taken, percent - taken
                return percent

            for index in range(len(periods)):  # what is too much by the end of a period is taken before it, the last ones first
                much = min(sum(booked[:index + 1]) - most[index], over)
                if much > MIN_PERCENT:
                    left = less(range(index, len(part) - 1, -1), much)
                    over, fits = over - much + left, fits and left <= MIN_PERCENT
            if kept and not fits:
                continue
            less([*sorted(range(len(part), len(periods)), key=lambda index: (-periods[index].price if dearest else 0.0, -index)), *range(len(part) - 1, -1, -1)], over)
            cost, charged = 0.0, level
            for index, period in enumerate(periods):
                booked[index] = period.booked if period.pinned else booked[index] if booked[index] > 1e-6 else 0.0
                room, kwh = period.room(charged)
                cost += 0.0 if period.pinned or room <= 0.0 else booked[index] * kwh / room * period.price
                charged += booked[index]
            if (cost <= most_cost + 1e-9 or not kept) and (count := count_starts(periods, booked, level, True)) <= starts:
                plans.append((count, cost, booked))
        if plans:
            return min(plans)[2]
    return None


def valid_ledger(ledger: Any) -> dict | None:
    """The stored ledger when it can be used, else None."""
    try:
        rows = [*ledger["rules"], *ledger["plan"]]
        numbers = [ledger["spent"], ledger["end"], ledger["drift"], *(value for row in rows for value in row[2:])]
        if not all(isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) for value in numbers) or ledger["spent"] < 0.0:
            return None
        for text in (ledger["until"], ledger["horizon"], ledger["at"], *(value for row in rows for value in row[:2])):
            if datetime.datetime.fromisoformat(text).tzinfo is not None:
                return None
        flags = isinstance(ledger["leaves"], bool) and isinstance(ledger["begun"], bool)
        return ledger if flags and isinstance(ledger["inputs"], int) and all(len(row) == 4 for row in rows) else None
    except (KeyError, TypeError, ValueError):
        return None


def _of_percent(parts: list[tuple[float, float]], percent: float, rest: float) -> float:
    """The cost of the first `percent` of the parts (percent, cost per percent); what they do not hold costs `rest` per percent."""
    cost = 0.0
    for part, unit in parts:
        taken = min(part, percent)
        cost, percent = cost + taken * unit, percent - taken
    return cost + percent * rest


class PlannerBlocks:
    """Fewer, longer charging blocks in the finished plan."""

    # of the charge that is next: {"until", "leaves": until is a departure, "spent", "drift" and "end" (the module text: percent, and the
    # level the rules' last plan has at "horizon"), "inputs" (what the rules planned by, as a number), "at", "begun" (the moves began the
    # block that was charging then, however often it is planned again), and of the last plan when it was changed "rules" (as the rules
    # booked it) and "plan" (as it became): [[start, done by, percent, cost]]}
    blocks_ledger: dict | None = None
    # the last plan: {"starts", "before", "extra", "total" (the whole charge's extra)} when it was changed, else None (the plan's overview)
    blocks_plan: dict | None = None

    def blocks_ledger_load(self, ledger: Any) -> None:
        """The stored ledger after a restart; a broken one is as none."""
        self.blocks_ledger = valid_ledger(ledger)

    def fewer_starts_max_cost(self) -> float:
        """The most fewer starts may cost extra per charge, in the user's currency. 0 is off."""
        value = self.config["ev_car"].get("fewer_starts_max_cost")
        valid = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        return max(float(value), 0.0) if valid else 0.0

    def collect_blocks(self, charging_plan: dict, charge_hours: dict, grid_prices: dict, work_overview: dict, trip: tuple) -> tuple[float, float]:
        """Move the charging of the charge that is next into fewer blocks. Returns the extra cost and kWh (another power can have another
        charging loss). trip: its departure and homecoming."""
        self.blocks_plan = None
        most = self.fewer_starts_max_cost()
        if most <= 0.0:
            self.blocks_ledger = None
            return 0.0, 0.0
        if self.plan_disabled() or self.kwh_trial:
            return 0.0, 0.0
        try:
            return self._collect_blocks(charging_plan, charge_hours, grid_prices, work_overview, trip, most)
        except Exception:  # noqa: BLE001 - the plan as the rules made it is a whole plan
            _LOGGER.exception("The charging could not be collected in fewer blocks: the plan is kept as it was")
            self.blocks_plan = None
            self._ledger_after_a_failure()
            return 0.0, 0.0

    def _ledger_after_a_failure(self) -> None:
        """The plan is the rules' own again. What the moved one had charged until now is counted in full, without what it saves later:
        that is not known, and the amount is a most."""
        ledger, self.blocks_ledger = self.blocks_ledger, None
        try:
            now = naive_timestamp(self.now())
            if ledger is not None and self._same_charge(ledger, now):
                at = datetime.datetime.fromisoformat(ledger["at"])
                paid, rules_paid = (self._charged_since(ledger[key], at, now)[1] if self.charger_plugged is not False else 0.0 for key in ("plan", "rules"))
                self.blocks_ledger = {**ledger, "spent": ledger["spent"] + max(paid - rules_paid, 0.0), "at": max(at, now).isoformat(), "rules": [], "plan": []}
        except Exception:  # noqa: BLE001 - a count that cannot be read is as none
            _LOGGER.exception("What fewer charging blocks have cost is not known any more")
        if not self.is_shadow:
            self.mark_dirty("runtime")

    def _collect_blocks(self, charging_plan: dict, charge_hours: dict, grid_prices: dict, work_overview: dict, trip: tuple, most: float) -> tuple[float, float]:
        now = naive_timestamp(self.now())
        until = next(iter(connection_ends(charging_plan, now, bool(self.smart_charging_enabled()))), None)
        periods = self._block_periods(charging_plan, charge_hours, grid_prices, trip, now, until)
        if until is None:  # no departure ahead: a charge is a day
            periods = [period for period in periods if period.start < now + datetime.timedelta(days=1)]
        level = self.battery_level()
        before = [period.booked for period in periods]
        need = sum(period.booked for period in periods if not period.pinned)
        spent = self._blocks_spent(periods, now, level)
        horizon = self._drift_horizon(now, until)
        inputs = self._block_inputs(charging_plan, grid_prices)
        drift = self._blocks_drift(periods, now, horizon, inputs, level)
        running = self._charging_now()
        block = self._block_going_on(periods, now, level) if running else []
        most_by = [period.most for period in periods]
        charged = going_on = 0.0
        for period, left in zip_longest(periods, block, fillvalue=0.0):
            charged += 0.0 if period.pinned else period.booked
            going_on += left
            if drift > MAX_DRIFT:
                period.most = min(period.most, max(charged, going_on))
            elif drift < -MAX_DRIFT:
                period.least = max(period.least, charged)
        starts = count_starts(periods, before, level, running)
        booked = rows = None
        if need > MIN_PERCENT and starts > 0 and (most > spent or block):
            limit = sum(period.booked_kwh * period.price for period in periods if not period.pinned) + most - spent
            least_kwh = self._least_block_kwh()
            current = periods[0]
            if running and current.start <= now and not current.pinned:
                # what is charging now goes on: it is not stopped to start again later. Also when only the moved plan has it, which
                # is then kept as long as it makes no more starts than the rules' plan
                # (or only a part of it)
                least = current.least = max(current.least, current.booked)
                if block and block[0] > current.booked + MIN_PERCENT:
                    current.least = max(least, min(block[0], need))
                    booked = fewest_blocks(periods, level, running, limit, starts + 1, least_kwh) or goes_on(periods, block, level, limit, most_by)
                    current.least = least
            if booked is None and most > spent:
                booked = fewest_blocks(periods, level, running, limit, starts, least_kwh)
        if booked is not None:
            rows = self._block_rows(charging_plan, charge_hours, periods, booked, level, grid_prices)
        # everything is worked out before the plan is touched: a failure until here leaves it as the rules made it
        plan, writes, extra, extra_kwh = None, [], 0.0, 0.0
        if rows is not None:
            moved = [charge_hours[period.start] for period in periods if not period.pinned and period.booked > 0.0]
            extra = sum(row["Cost"] for row in rows.values()) - sum(row["Cost"] for row in moved)
            extra_kwh = sum(row["kWh"] for row in rows.values()) - sum(row["kWh"] for row in moved)
            plan = {
                "starts": count_starts(periods, booked, level, running), "before": starts, "extra": round(extra, 2), "total": round(spent + extra, 2),
            }
            writes = [*self._blocks_on_the_row(charging_plan, work_overview, extra), *self._block_levels(charging_plan, periods, booked)]
        # a block the moves began is theirs to its end, also while the rules book the same
        begun = bool(block) and (before if rows is None else booked)[0] > 0.0
        kept = booked if rows is not None else before if begun else None
        ledger = self._new_ledger(periods, before, kept, level, now, until, spent, drift, horizon, inputs, begun)
        old = self.blocks_ledger or {}
        if not self.is_shadow and (round(spent, 2) != round(old.get("spent", 0.0), 2) or [row[0] for row in ledger["plan"]] != [row[0] for row in old.get("plan", [])]):
            self.mark_dirty("runtime")
        self.blocks_ledger, self.blocks_plan = ledger, plan
        if rows is not None:
            for period in periods:
                if not period.pinned:
                    charge_hours.pop(period.start, None)
            charge_hours.update(rows)
            for container, key, value in writes:
                container[key] = value
        return extra, extra_kwh

    def blocks_overview(self) -> list[str]:
        """The line above the plan's table that says why the charging is not in the cheapest periods, with what that costs the whole charge."""
        plan = self.blocks_plan
        if not plan:
            return []
        return [f"\n🔗 {self.t('ui.cheap_grid_charge_hours.fewer_starts', starts=plan['starts'], before=plan['before'], extra=f'{max(plan['total'], 0.0):.2f}')}\n"]

    def _charging_now(self) -> bool:
        """The charger charges: going on is no new start."""
        status = self.get_state(self.config["charger"]["entity_ids"]["status_entity_id"], try_history=False, error_state="unavailable")
        return status in CHARGER_CHARGING_STATUS or (self.charger_action == "charge" and self.charger_plugged is not False)

    def _block_periods(self, charging_plan: dict, charge_hours: dict, grid_prices: dict, trip: tuple, now, until) -> list[Period]:
        """The price periods until the car leaves, with what the rules booked in them."""
        sources = self.grid_price_cache.get("sources") or {}
        last = None if until is None else self.last_charging_hour(until) + datetime.timedelta(hours=1)
        buffer = None if until is None else reset_time_to_hour(until - datetime.timedelta(hours=self.departure_buffer_hours()))
        today = charging_plan[0]
        drive = today["offday_battery_level_needed"] if today["offday"] else 0.0  # what the plan has the car drive before midnight
        floor = self.get_min_daily_battery_level() - self.battery_level() + drive
        above_max = any(plan_day["trip"] and plan_day["trip_battery_level_above_max"] > 0.0 for day, plan_day in charging_plan.items() if isinstance(day, int))
        booked_hours = {hour: value for hour, value in charge_hours.items() if isinstance(hour, datetime.datetime)}
        learned = self.soc_power_learning_enabled()
        top = self.get_max_recommended_charge_limit_battery_level() - self.battery_level()
        ends = {start: end for start, end, _ in price_intervals(grid_prices)}
        hours = sorted(booked_hours)
        periods, charged, kept = [], 0.0, 0.0
        for price_start in sorted(grid_prices):
            if until is not None and price_start >= until:
                break
            end = ends[price_start]
            if end <= now:
                continue
            keys = hours[bisect_left(hours, price_start):bisect_left(hours, end)]
            start = keys[0] if keys else self.change_timestamp_with_minutes(charging_plan, price_start)
            if start >= end:
                start = price_start
                home = False
            else:
                home = not self.car_at_work(charging_plan, start) and not any(self.available_for_charging_prediction(charging_plan, start, *trip))
            value = booked_hours.get(start)
            sun = self.period_solar_kwh(start, (end - max(start, now)).total_seconds() / 3600) > 0.0
            published = str(sources.get(price_start, "")).endswith(":real")
            pinned = value is not None and (
                sun or not published or len(keys) > 1 or value["Cost"] is None or any(value.get(rule) for rule in KEPT_RULES) or (above_max and bool(value.get("trip")))
            )
            free = not pinned and home and published and (value is not None or (not self.grid_blocked(start) and (last is None or start < last)))
            period = Period(
                start=start, end=end, price=grid_prices[price_start], pinned=pinned, free=free and not sun, sun=free and sun,
                booked=value["battery_level"] if value else 0.0, booked_kwh=value["kWh"] if value else 0.0, room=self._period_room(start, end, learned, until),
            )
            if pinned:
                kept += period.booked
            else:
                charged += period.booked
            # put off only while the battery holds what it must, and never into or inside the hours before the departure
            period.least = charged if buffer is not None and end >= buffer else min(charged, max(floor, 0.0))
            # nor above the max recommended level earlier than the plan is, and not before the sun
            period.most = charged if sun else max(charged, top - kept + (drive if start >= today["end_of_day"] else 0.0))
            periods.append(period)
        return periods

    def _period_room(self, start, end, learned: bool, until) -> Callable[[float], tuple[float, float]]:
        known: dict[int, tuple[float, float]] = {}

        def room(level: float) -> tuple[float, float]:
            key = round(level) if learned else 0
            if key not in known:
                kwh, kw = self.period_charge_capacity(start, level, until, period_end=end)
                known[key] = (self.kwh_to_percentage(kwh, include_charging_loss=True, kw=kw), kwh) if kwh > 0.0 else (0.0, 0.0)
            return known[key]

        return room

    def _least_block_kwh(self) -> float:
        """The least kWh worth a period of the plan: the rules' bound (``add_to_charge_hours``). None of its own with the learned power, as there."""
        if self.soc_power_learning_enabled():
            return 0.0
        return max(min(self.config["cron_interval"] / 60 * self.max_kwh_charging / 2, self.config["ev_car"]["battery_size"] / 100 / 2), 0.2)

    def _blocks_spent(self, periods: list[Period], now, level: float) -> float:
        """What the moves have cost the charge so far (the module text). Doubt is counted as cost: the amount is a most."""
        ledger = self.blocks_ledger
        if ledger is None or not self._same_charge(ledger, now):
            return 0.0
        at = datetime.datetime.fromisoformat(ledger["at"])
        if now <= at or self.charger_plugged is False or not ledger["plan"]:
            return ledger["spent"]
        percent, paid, _ = self._charged_since(ledger["plan"], at, now)
        rules_percent, rules_paid, rules_left = self._charged_since(ledger["rules"], at, now)
        extra, ahead = paid - rules_paid, percent - rules_percent
        # what was charged too little the rules book again, and what was charged too much they leave out
        need = sum(period.booked for period in periods if not period.pinned)
        added, left_out = [], []
        for period in periods:
            if period.pinned:
                continue
            old, unit = rules_left.pop(period.start, (0.0, 0.0))
            if period.booked > old:
                added.append((period.booked - old, period.booked_kwh / period.booked * period.price))
            elif period.booked < old:
                left_out.append((old - period.booked, unit))
        left_out.extend(rules_left.values())
        cheapest = cheapest_cost(periods, need + max(ahead, 0.0), level) - cheapest_cost(periods, need - max(-ahead, 0.0), level)
        if ahead > 0.0:
            extra -= min(_of_percent(sorted(left_out, key=lambda part: part[1]), ahead, cheapest / ahead), cheapest)
        elif ahead < 0.0:
            extra += max(_of_percent(sorted(added, key=lambda part: -part[1]), -ahead, cheapest / -ahead), cheapest)
        return ledger["spent"] + max(extra, 0.0)

    def _blocks_drift(self, periods: list[Period], now, horizon, inputs: int, level: float) -> float:
        """How much higher (lower: below 0) the rules now end the charge than they did before it was moved (the module text)."""
        ledger = self.blocks_ledger
        if ledger is None or not self._same_charge(ledger, now):
            return 0.0
        at = datetime.datetime.fromisoformat(ledger["at"])
        if ledger["horizon"] != horizon.isoformat() or ledger["inputs"] != inputs or now <= at or self.charger_plugged is False:
            return ledger["drift"]
        ahead = abs(self._charged_since(ledger["plan"], at, now)[0] - self._charged_since(ledger["rules"], at, now)[0])
        if ahead <= MIN_PERCENT:
            return ledger["drift"]
        return ledger["drift"] + min(max(self._end_level(periods, level, horizon) - ledger["end"], -ahead), ahead)

    def _drift_horizon(self, now, until) -> datetime.datetime:
        """When the charge ends for the level that is followed: the departure, else the same moment for a day."""
        if until is not None:
            return until
        old = datetime.datetime.fromisoformat(self.blocks_ledger["horizon"]) if self.blocks_ledger else now
        return old if now < old <= now + datetime.timedelta(days=1) else now + datetime.timedelta(days=1)

    @staticmethod
    def _end_level(periods: list[Period], level: float, horizon) -> float:
        return level + sum(period.booked for period in periods if period.start < horizon)

    def _block_inputs(self, charging_plan: dict, grid_prices: dict) -> int:
        """What the rules plan by, as a number that changes with it: the settings, the chosen hours, the published prices and the days'
        departures. Not the forecasts of prices, sun and temperature: they are new every hour, and the level would then hardly be followed.
        What they change is counted as the moves', never more than was moved."""
        days = [
            (
                day, plan_day["workday"], plan_day["trip"], plan_day["offday"],
                *(str(plan_day[key]) for planned, key in (("workday", "work_goto"), ("trip", "trip_goto")) if plan_day[planned]),
            )
            for day, plan_day in charging_plan.items() if isinstance(day, int)
        ]
        sources = self.grid_price_cache.get("sources") or {}
        prices = [(str(start), round(price, 2)) for start, price in sorted(grid_prices.items()) if str(sources.get(start, "")).endswith(":real")]
        prefixes = tuple(key for key in PLAN_SETTINGS if key.endswith("_"))
        settings = sorted((key, str(value)) for key, value in self._snap.settings.items() if key in PLAN_SETTINGS or key.startswith(prefixes))
        return zlib.crc32(repr((days, prices, settings, sorted(self.hour_choices.items()))).encode())

    def _block_going_on(self, periods: list[Period], now, level: float) -> list[float]:
        """What is left in the last plan of the block that is charging now, percent per period from the first one. Only when the moves have
        begun it: a charge of the rules' own may end where theirs does."""
        ledger = self.blocks_ledger
        if ledger is None or not ledger["plan"] or not periods or periods[0].start > now or not self._same_charge(ledger, now):
            return []
        at = datetime.datetime.fromisoformat(ledger["at"])
        planned, rules = ({datetime.datetime.fromisoformat(row[0]): (datetime.datetime.fromisoformat(row[1]), row[2]) for row in ledger[key]} for key in ("plan", "rules"))
        # the block that is charging now: its first period, and when it ends. (A period that is as good as full is charged on through)
        first = last = previous = None
        for start, (done, _) in sorted(planned.items()):
            if previous is None or start - last > (start - previous) * (1 - FULL):
                if first is not None and last > now:
                    break
                first = start
            previous, last = start, done
        if first is None or not first <= now < last:
            return []
        # (what starts at this moment is not begun yet: the charging until now can be a chosen hour, which is not in the ledger)
        begun = (first < now and planned[first][1] - rules.get(first, (None, 0.0))[1] > MIN_PERCENT) or (ledger["begun"] and first <= at)
        left = self._charged_since(ledger["plan"], at, now)[2]
        block, end = [], periods[0].start
        for index, period in enumerate(periods if begun else ()):
            # (forecast sun that came in the period that is charging does not break it off)
            if period.pinned or not (period.free or (period.sun and index == 0)) or period.start != end or period.start not in planned:
                break
            room = period.room(level)[0]
            block.append(min(left[period.start][0], room) if period.start in left else room)
            end = period.end
        return block

    def _same_charge(self, ledger: dict, now) -> bool:
        """The charge the ledger is of is not over: its departure is ahead, or the car has stood plugged in since."""
        if now < datetime.datetime.fromisoformat(ledger["until"]):
            return True
        return ledger["leaves"] and self.charger_plugged is True and not self.plugged_in_since(datetime.datetime.fromisoformat(ledger["at"]))

    @staticmethod
    def _charged_since(rows: list, at, now) -> tuple[float, float, dict]:
        """Of a ledger's bookings: the percent and the cost charged since at, and what is left {start: (percent, cost per percent)}."""
        percent = paid = 0.0
        left = {}
        for start, done, booked, cost in rows:
            begun, done = max(datetime.datetime.fromisoformat(start), at), datetime.datetime.fromisoformat(done)
            share = 1.0 if done <= now else max((now - begun) / (done - begun), 0.0) if done > begun else 0.0
            percent += booked * share
            paid += cost * share
            if share < 1.0 and booked > 0.0:
                left[datetime.datetime.fromisoformat(start)] = (booked * (1.0 - share), cost / booked)
        return percent, paid, left

    def _new_ledger(self, periods: list[Period], before: list[float], booked: list[float] | None, level: float, now, until, spent: float, drift: float, horizon, inputs: int, begun: bool = False) -> dict:
        old = self.blocks_ledger
        leaves = until is not None
        if old and self._same_charge(old, now) and (not leaves or datetime.datetime.fromisoformat(old["until"]) <= now):
            # no departure ahead: a charge is then a day. And past its departure the charge is still the same one
            until, leaves = datetime.datetime.fromisoformat(old["until"]), old["leaves"]
        elif until is None:
            until = now + datetime.timedelta(days=1)

        def rows(bookings: list[float]) -> list:
            result, charged = [], level
            for period, percent in zip(periods, bookings):
                if percent > 0.0 and not period.pinned:
                    room, kwh = period.room(charged)
                    start = max(period.start, now)
                    done = start + (min(period.end, until) - start if until > start else period.end - start) * (min(percent / room, 1.0) if room > 0.0 else 1.0)
                    unit = (kwh / room if room > 0.0 else period.booked_kwh / percent) * period.price
                    result.append([period.start.isoformat(), done.isoformat(), percent, percent * unit])
                charged += percent
            return result

        return {
            "until": until.isoformat(), "leaves": leaves, "spent": spent, "at": now.isoformat(),
            "begun": begun, "drift": drift, "end": self._end_level(periods, level, horizon), "horizon": horizon.isoformat(), "inputs": inputs,
            "rules": [] if booked is None else rows(before), "plan": [] if booked is None else rows(booked),
        }

    def _block_rows(self, charging_plan: dict, charge_hours: dict, periods: list[Period], booked: list[float], level: float, grid_prices: dict) -> dict | None:
        """The plan's hours for the new bookings; None when they do not fit what is left of the kWh per charge limit."""
        old = {period.start: charge_hours[period.start] for period in periods if period.booked > 0.0}
        # what the charging that moves away is for goes with it: the notices before a departure ask for it
        given = [
            old[period.start] for period, percent in zip(periods, booked)
            if not period.pinned and percent < period.booked - MIN_PERCENT
        ]
        purposes = {mark: True for row in given for mark, value in row.items() if value is True and mark not in PRICE_MARKS}
        cheap = [mark for mark in PRICE_MARKS if any(row.get(mark) for row in given)]
        average: list = []
        rows = {}
        for period, percent in zip(periods, booked):
            if period.pinned:
                level += percent
                continue
            if percent <= 0.0:
                continue
            room, kwh = period.room(level)
            level += percent
            bought = percent * kwh / room
            own = old.get(period.start, {})
            marks = {mark: True for mark, value in own.items() if value is True}
            if percent > period.booked + MIN_PERCENT:
                marks.update(purposes)
                if not own and cheap:
                    # cheap by its own price, and no cheaper than what was moved: the live control charges higher for it
                    very, ultra = self.cheap_price_check(average, grid_prices, period.price)
                    if ultra or very:
                        marks["half_min_avg_price" if ultra and "half_min_avg_price" in cheap else "under_min_avg_price"] = True
            if len(marks) > 1:
                marks.pop("no_rule", None)
            rows[period.start] = {
                "Cost": round(bought * period.price, 2), "kWh": round(bought, 2), "battery_level": round(percent, 2),
                "Price": round(period.price, 2), "ChargingAmps": self.hour_charging_amps(period.start), **(marks or {"no_rule": True}),
            }
        return rows if self._fits_the_kwh_limit(charging_plan, charge_hours, periods, rows) else None

    def _fits_the_kwh_limit(self, charging_plan: dict, charge_hours: dict, periods: list[Period], rows: dict) -> bool:
        """The same percent can take more kWh at another power (its charging loss). A rounding over is taken off the largest row."""
        connections = self.kwh_connections
        if connections is None:
            return True
        moved = {period.start for period in periods if not period.pinned}
        booked = connections.booked(charging_plan, {**{hour: row for hour, row in charge_hours.items() if hour not in moved}, **rows}).get(0, 0.0)
        over = booked - (connections.budget(0) - connections.sun.get(0, 0.0))
        if over >= MIN_ROOM_KWH:
            return False
        if over > 1e-6:
            row = max(rows.values(), key=lambda row: row["kWh"])
            row["Cost"] = round(row["Cost"] - over * row["Price"], 2)
            row["kWh"] = round(row["kWh"] - over, 2)
        return True

    @staticmethod
    def _block_levels(charging_plan: dict, periods: list[Period], booked: list[float]) -> list[tuple[dict, str, list]]:
        """The days' levels for the charging that is moved to another day, by the rules' own count (``add_charging_to_days``): what is
        charged before work is in the midnight before it. The level at the departure stays. [(plan day, key, new list)]"""
        days = {day: plan_day for day, plan_day in charging_plan.items() if isinstance(day, int)}
        dates = {plan_day["start_of_day"].date(): day for day, plan_day in days.items()}
        moved: dict[tuple[int, str], float] = {}
        for period, percent in zip(periods, booked):
            at = dates.get(period.start.date())
            if period.pinned or at is None or percent == period.booked:
                continue
            before_work = days[at]["workday"] and period.start < naive_timestamp(days[at]["work_goto"])
            first = {"battery_level_at_midnight": at - 1 if before_work else at, "battery_level_after_work": at, "battery_level_before_work": at if before_work else at + 1}
            for key, since in first.items():
                for day in days:
                    if day >= since:
                        moved[day, key] = moved.get((day, key), 0.0) + percent - period.booked
        return [(days[day], key, [*days[day][key], percent]) for (day, key), percent in moved.items() if abs(percent) > MIN_PERCENT]

    @staticmethod
    def _blocks_on_the_row(charging_plan: dict, work_overview: dict, extra: float) -> list[tuple[dict, str, float]]:
        """The departure plan's row that buys the charging pays the extra. [(row, key, new value)]"""
        row = next((row for _, row in sorted(work_overview.items()) if row["bought_kwh"] > 0.0 and row["bought_cost"] is not None), None)
        if row is None:
            return []
        plan_day, key = charging_plan[row["day"]], f"{'work' if row['event_type'] == 'workday' else row['event_type']}_total_cost"
        return [
            (row, "bought_cost", row["bought_cost"] + extra), (plan_day, key, plan_day[key] + extra),
            *([(row, "cost", row["cost"] + extra)] if row["cost"] is not None else []),
        ]
