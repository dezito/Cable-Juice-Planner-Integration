"""The plan's side of the kWh per charge limit (ev_car.max_kwh_per_charge; the count and the stop: control/connection_kwh.py).

The limit holds while the plan is made, not on a finished plan: a booking gets no more than what is left (``add_to_charge_hours``,
the one place every rule books through), and the forecast sun is cut to it. So the levels, the totals, the departures and what is
missing for them are those of the plan that is shown, in every charging method and in the comparison plan.

The plan's hours are divided into connections: a connection ends when the car leaves, at a departure for work or a trip, or on a day
without work when its typical driving begins (Smart: at its 07:00). The first connection has what is left of the limit, each later one
the whole limit: the plan counts on the car being driven, so it also counts on it being plugged in again.

The rules book day by day, so the first ones would use up what is left in today's dear hours. The plan is therefore first made without
the limit for the first connection (``kwh_trial``, on a clone): of the hours it books there, the cheapest that hold what is left are the
only ones the real plan may use. Only the grid is planned that way. The sun gets what the limit leaves beside the planned grid
charge, as a departure is not to depend on the forecast.
"""
from __future__ import annotations

import datetime
import logging
import math
from bisect import bisect_left, bisect_right
from collections.abc import Collection
from copy import deepcopy
from dataclasses import dataclass, field

from ...const import SMART_DEFAULT_DEPARTURE_TIME
from ...prices.intervals import naive_timestamp, price_interval_at
from ..control.connection_kwh import kwh_per_charge_limit
from ..temperature_efficiency import DRIVE_HOURS

_LOGGER = logging.getLogger(__name__)

# less room than this books nothing (the plan rounds to hundredths, a meter counts in tenths)
MIN_ROOM_KWH = 0.05


def _hundredths_down(kwh: float) -> float:
    return math.floor(kwh * 100 + 1e-6) / 100


def connection_ends(charging_plan: dict, now: datetime.datetime, smart: bool) -> list[datetime.datetime]:
    """When the plan has the car leave the charger, after now (the module text)."""
    drive_start = SMART_DEFAULT_DEPARTURE_TIME if smart else datetime.time(DRIVE_HOURS[0])
    ends = set()
    for day, plan_day in charging_plan.items():
        if not isinstance(day, int):
            continue
        if plan_day["workday"]:
            ends.add(naive_timestamp(plan_day["work_goto"]))
        if plan_day["trip"]:
            ends.add(naive_timestamp(plan_day["trip_goto"]))
        if plan_day["offday"] and plan_day["offday_battery_level_needed"] > 0.0:
            ends.add(datetime.datetime.combine(plan_day["start_of_day"].date(), drive_start))
    return sorted(end for end in ends if end > naive_timestamp(now))


def cheapest_share(booked: dict, prices: dict, left: float, last: Collection = ()) -> dict:
    """{hour: kWh} of the booked hours that hold ``left``: the cheapest, the earlier first at the same price, and those in ``last``
    after all others whatever their price; the last one only the part that is left."""
    share = {}
    for hour in sorted(booked, key=lambda hour: (hour in last, prices.get(hour, math.inf), hour)):
        kwh = _hundredths_down(min(booked[hour], left))
        if kwh < MIN_ROOM_KWH:
            break
        share[hour] = kwh
        left -= kwh
    return share


@dataclass
class KwhConnections:
    """What each connection of a plan may still take, while the plan is made."""

    now: datetime.datetime
    smart: bool
    limit: float
    left: float  # for the first connection
    trial: bool = False  # the first connection has no limit
    share: dict | None = None  # the first connection's hours and their kWh (cheapest_share); None: it all fits
    wanted: list | None = None  # the grid kWh per connection of the trial; None without one
    sun: dict = field(default_factory=dict)  # connection -> the kWh of sun counted in it
    limited: set = field(default_factory=set)  # the connections where the limit gave a rule less than it asked for
    _ends: tuple = (0, ())

    def ends(self, charging_plan: dict) -> list[datetime.datetime]:
        # (the days are added one at a time, and a trip books its charge before the later ones are there)
        days = sum(1 for day in charging_plan if isinstance(day, int))
        if self._ends[0] != days:
            self._ends = (days, connection_ends(charging_plan, self.now, self.smart))
        return self._ends[1]

    def index(self, charging_plan: dict, hour: datetime.datetime) -> int:
        """The connection an hour belongs to."""
        return bisect_right(self.ends(charging_plan), naive_timestamp(hour))

    def before(self, charging_plan: dict, departure: datetime.datetime) -> int:
        """The connection a departure ends."""
        return bisect_left(self.ends(charging_plan), naive_timestamp(departure))

    def budget(self, index: int) -> float:
        if index > 0:
            return self.limit
        return math.inf if self.trial else self.left

    def booked(self, charging_plan: dict, charge_hours: dict) -> dict[int, float]:
        """Grid kWh per connection."""
        kwh: dict[int, float] = {}
        for hour, value in charge_hours.items():
            if isinstance(hour, datetime.datetime):
                index = self.index(charging_plan, hour)
                kwh[index] = kwh.get(index, 0.0) + value["kWh"]
        return kwh

    def room(self, charging_plan: dict, charge_hours: dict, hour: datetime.datetime) -> float:
        """The kWh a rule can still book in an hour, 0 when it is too little to book."""
        index = self.index(charging_plan, hour)
        room = self.budget(index) - self.sun.get(index, 0.0) - self.booked(charging_plan, charge_hours).get(index, 0.0)
        if index == 0 and self.share is not None:
            room = min(room, self.share.get(hour, 0.0) - (charge_hours[hour]["kWh"] if hour in charge_hours else 0.0))
        if not math.isfinite(room):
            return room
        return _hundredths_down(room) if room >= MIN_ROOM_KWH else 0.0


class PlannerKwhLimit:
    """The limit in the plan."""

    # what the plan being made may take per connection; None without a limit (then nothing in this module is used)
    kwh_connections: KwhConnections | None = None
    kwh_trial = False  # True on the clone that plans the first connection without the limit
    # the first connection of the last plan: {"left", "cut"} kWh, None without a limit (the plan's overview)
    kwh_limit_plan: dict | None = None

    def start_kwh_connections(self, energy_prediction) -> None:
        """Before the plan is made: what each connection may take, with a trial for the first one's cheapest hours."""
        self.kwh_connections = self.kwh_limit_plan = None
        left = self.kwh_per_charge_budget()
        if left is None or self.plan_disabled():
            return
        connections = KwhConnections(self.now(), bool(self.smart_charging_enabled()), kwh_per_charge_limit(self.config), left, trial=self.kwh_trial)
        if not self.kwh_trial:
            try:
                self._kwh_limit_trial(connections, energy_prediction)
            except Exception:  # noqa: BLE001 - without the trial the limit still holds, only not in the cheapest hours of them all
                _LOGGER.exception("The plan without the kWh per charge limit failed: what is left is planned day by day")
                connections.share = connections.wanted = None
        self.kwh_connections = connections

    def _kwh_limit_trial(self, connections: KwhConnections, energy_prediction) -> None:
        trial = self.shadow_clone({})
        trial.kwh_trial = True
        hours = trial.build_charging_plan(deepcopy(energy_prediction))
        if hours is None:
            return
        booked = trial.kwh_connections.booked(trial.charging_plan, hours)
        connections.wanted = [booked.get(index, 0.0) for index in range(max(booked, default=0) + 1)]
        if connections.wanted[0] <= connections.left + 1e-6:
            return
        first = {
            hour: value["kWh"] for hour, value in hours.items()
            if isinstance(hour, datetime.datetime) and trial.kwh_connections.index(trial.charging_plan, hour) == 0
        }
        grid_prices = {start: self.buy_value(price) for start, price in self.get_grid_prices().items()}
        intervals = {hour: price_interval_at(grid_prices, hour) for hour in first}
        prices = {hour: grid_prices[interval[0]] for hour, interval in intervals.items() if interval is not None and interval[0] in grid_prices}
        # an hour the user chose to charge in keeps its part, whatever its price
        prices.update({hour: -math.inf for hour in first if hours[hour].get("chosen_hour")})
        # and a quiet hour the trial opened for the whole need is used only when the open hours do not hold what is left
        connections.share = cheapest_share(first, prices, connections.left, {hour for hour in first if hours[hour].get("quiet_needed")})

    def kwh_limit_room(self, charging_plan: dict, charge_hours: dict, hour, wanted: float) -> float:
        """What of `wanted` kWh the limit lets a rule book in an hour; all of it without a limit."""
        connections = self.kwh_connections
        if connections is None:
            return wanted
        room = connections.room(charging_plan, charge_hours, hour)
        if room >= wanted:
            return wanted
        if wanted - room > 0.01:
            connections.limited.add(connections.index(charging_plan, hour))
        return room

    def kwh_limit_holds_back(self, charging_plan: dict, departure) -> dict | None:
        """The limit gave less than asked for before this departure: {"limit_kwh", "left_kwh"} for the reason, else None."""
        connections = self.kwh_connections
        if connections is None or (index := connections.before(charging_plan, departure)) not in connections.limited:
            return None
        return {"limit_kwh": round(connections.limit, 2), "left_kwh": round(connections.budget(index), 2)}

    def limit_the_sun(self, charging_plan: dict, charge_hours: dict, day: int, departure, sun_after: float, sun_between: float) -> tuple[float, float]:
        """Cut a day's forecast sun to what the limit leaves of it beside the grid charge the trial planned. departure, sun_after
        and sun_between are future.py's (percent of the battery); returns the last two after the cut."""
        connections, plan_day = self.kwh_connections, charging_plan[day]
        percent, kwh = sum(plan_day["solar_prediction"]), sum(plan_day["solar_kwh_prediction"])
        if connections is None or connections.wanted is None or percent <= 0.0 or kwh <= 0.0:
            return sun_after, sun_between
        if departure is None:
            noon = datetime.datetime.combine(plan_day["start_of_day"].date(), datetime.time(12))
            parts = [(connections.index(charging_plan, max(noon, naive_timestamp(self.now()))), percent)]
        else:
            first = min(plan_day[goto] for planned, goto in (("workday", "work_goto"), ("trip", "trip_goto")) if plan_day[planned])
            parts = [
                (connections.before(charging_plan, first), percent - sun_after - sun_between),
                (connections.index(charging_plan, first), sun_between),
                (connections.index(charging_plan, departure), sun_after),
            ]
        booked = connections.booked(charging_plan, charge_hours)
        kept = []
        for index, part in parts:
            part_kwh = max(part, 0.0) * kwh / percent
            # the grid charge the trial planned for it, or what is booked already (a later connection can take over a need)
            planned = max(connections.wanted[index] if index < len(connections.wanted) else 0.0, booked.get(index, 0.0))
            room = max(connections.budget(index) - planned - connections.sun.get(index, 0.0), 0.0)
            taken = min(part_kwh, room)
            connections.sun[index] = connections.sun.get(index, 0.0) + taken
            kept.append(max(part, 0.0) * (taken / part_kwh if part_kwh > 0.0 else 1.0))
        cut = sum(kept) - percent
        if cut < -0.001:
            self.cut_solar(plan_day, cut)
        return (sun_after, sun_between) if departure is None else (kept[2], kept[1])

    def finish_kwh_connections(self, charging_plan: dict, charge_hours: dict) -> None:
        """After the plan is made: what the overview says of the limit."""
        connections = self.kwh_connections
        if connections is None or connections.wanted is None:
            return
        booked = connections.booked(charging_plan, charge_hours).get(0, 0.0)
        self.kwh_limit_plan = {"left": round(connections.left, 2), "cut": round(max(connections.wanted[0] - booked, 0.0), 2)}
