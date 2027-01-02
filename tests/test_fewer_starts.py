"""Fewer charging blocks (engine/planner/blocks.py, ev_car.fewer_starts_max_cost): the charging is moved into fewer, longer
blocks for at most the set extra cost per charge, and never at the cost of the departure, the site, the sun or a choice."""
from __future__ import annotations

import datetime
import itertools
import json
import random
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine
from custom_components.cable_juice_planner.engine.planner import blocks
from custom_components.cable_juice_planner.engine.planner.blocks import Period, cheapest_cost, count_starts, fewest_blocks, valid_ledger
from custom_components.cable_juice_planner.engine.planner.hour_rules import CHARGE
from custom_components.cable_juice_planner.engine.planner.kwh_limit import KwhConnections
from custom_components.cable_juice_planner.flow.schema import build_schema
from custom_components.cable_juice_planner.management.backup import async_restore_databases

from .test_departure_readiness import PLUG_IN, VIRTUAL, Car, _notify, _plan_day
from .engine_helpers import DAY, OPTIONS, PLUGGED_IN, TEXTS, TZ, snapshot
from .test_notices import CHEAP, OFFLINE, UNAVAILABLE, _cheap, _job
from .test_reference_scenarios import _quarters

T0 = datetime.datetime(2026, 10, 22, 0, 0)
QUARTER = datetime.timedelta(minutes=15)
METHODS = ["fremsynet", "smart", "weekly"]
WORK = {"workplan_charging": True, "workday_friday": True, "workday_departure_friday": datetime.time(7, 0), "workday_distance_needed_friday": 120.0}


def _period(index: int, price: float, booked: float = 0.0, room: float = 3.0, **kwargs) -> Period:
    start = T0 + index * QUARTER
    return Period(**{
        "start": start, "end": start + QUARTER, "price": price, "free": True, "booked": booked, "booked_kwh": booked, "pinned": False,
        "room": lambda level: (room, room), **kwargs,
    })


# ---------------------------------------------------------------------- #
# the search
# ---------------------------------------------------------------------- #


def test_a_part_charge_ends_a_block_and_a_hole_in_the_prices_does_too() -> None:
    periods = [_period(index, 1.0) for index in range(4)]
    assert count_starts(periods, [3.0, 3.0, 1.0, 0.0], 0.0, False) == 1
    assert count_starts(periods, [3.0, 1.0, 3.0, 0.0], 0.0, False) == 2, "it stops when the part is charged, and starts again"
    assert count_starts(periods, [3.0, 3.0, 0.0, 3.0], 0.0, True) == 1, "a charge that goes on is no start"
    assert count_starts([periods[0], periods[2]], [3.0, 3.0], 0.0, False) == 2


def _brute_force(periods: list[Period], need: float, room: float) -> dict[int, float]:
    """starts -> the least cost, of every plan whose part charge is the last one."""
    count, best = -(-need // room), {}
    for chosen in itertools.combinations(range(len(periods)), int(count)):
        if not all(periods[index].free for index in chosen):
            continue
        booked = [0.0] * len(periods)
        for index in chosen:
            booked[index] = room
        booked[chosen[-1]] = need - room * (count - 1)
        charged = list(itertools.accumulate(booked))
        if any(done < period.least - 1e-9 or done > period.most + 1e-9 for done, period in zip(charged, periods)):
            continue
        starts = count_starts(periods, booked, 0.0, False)
        cost = sum(percent * period.price for percent, period in zip(booked, periods))
        best[starts] = min(best.get(starts, float("inf")), cost)
    return best


@pytest.mark.parametrize("seed", range(40))
def test_the_search_finds_the_fewest_starts_and_the_cheapest_of_them(seed: int) -> None:
    rnd = random.Random(seed)
    need = rnd.choice([9.0, 10.0, 12.0, 13.5])
    periods = [_period(index, round(rnd.uniform(0.2, 2.0), 2), free=rnd.random() > 0.15) for index in range(11)]
    periods[0].booked = need  # (only the sum counts for the search)
    if seed % 3 == 0:
        periods[7].least = 3.0
    if seed % 4 == 0:
        periods[5].most = 6.0
    best = _brute_force(periods, need, 3.0)
    if not best:
        return
    limit = min(best.values()) + rnd.choice([0.0, 0.5, 2.0, 50.0]) + 1e-6
    wanted = min((starts for starts, cost in best.items() if cost <= limit))
    booked = fewest_blocks(periods, 0.0, False, limit, 99)
    assert sum(booked) == pytest.approx(need)
    assert count_starts(periods, booked, 0.0, False) == wanted
    assert sum(percent * period.price for percent, period in zip(booked, periods)) == pytest.approx(best[wanted])
    assert all(period.free for period, percent in zip(periods, booked) if percent)
    assert fewest_blocks(periods, 0.0, False, limit, wanted) is None, "nothing with fewer starts for the money"


def test_a_small_rest_at_the_end_is_not_lost() -> None:
    """51 full periods and a third of one: a plan that lacks the last bit is not taken for one that is done."""
    periods = [_period(index, 1.0 + 0.1 * (index % 2), room=1.17) for index in range(96)]
    left = 60.0
    for period in sorted(periods, key=lambda period: (period.price, period.start)):
        period.booked = min(1.17, left)
        left -= period.booked
    booked = fewest_blocks(periods, 0.0, False, 1000.0, 40, 0.3)
    assert sum(booked) == pytest.approx(60.0) and count_starts(periods, booked, 0.0, False) == 1


def test_negative_prices_are_not_cut_off_by_the_limit() -> None:
    """A dear period first and one that pays later: the sum is what counts."""
    periods = [_period(0, 2.0, 3.0), _period(1, -2.0), _period(2, 1.0, 3.0)]
    assert fewest_blocks(periods, 0.0, False, 1.0, 2) == [0.0, 3.0, 3.0]


def test_what_stays_is_counted_and_not_moved() -> None:
    periods = [_period(0, 1.0, 3.0), _period(1, 1.5), _period(2, 1.0, 3.0, pinned=True, free=False), _period(3, 1.5)]
    assert fewest_blocks(periods, 0.0, False, 10.0, 2) == [0.0, 3.0, 3.0, 0.0]


# ---------------------------------------------------------------------- #
# the plan
# ---------------------------------------------------------------------- #


def _plan(limit: float | None, *, hour: int = 20, options: dict | None = None, prepare=None, quarters: bool = True, change=None, day: datetime.date = DAY, databases: dict | None = None, **kwargs):
    now = datetime.datetime.combine(day, datetime.time(hour, 0))
    extra = {} if limit is None else {"fewer_starts_max_cost": limit}
    engine = CJPEngine(const.build_config({**OPTIONS, **(options or {}), **extra}), "cjp_test", TEXTS)

    def snap():
        result = snapshot(now, **{**PLUGGED_IN, **kwargs})
        result = _quarters(result) if quarters else result
        if change:
            change(result)
        return result

    started = engine.run_job(snap(), engine.startup, databases or {})
    assert started.error is None, started.error
    if prepare:
        prepare(engine)
    result = engine.run_job(snap(), engine.charge_if_needed, True)
    assert result.error is None and engine.charger_mode == "normal", result.error
    return engine, result


def _hours(engine: CJPEngine) -> dict[datetime.datetime, dict]:
    return {key: engine.charge_hours[key] for key in sorted(key for key in engine.charge_hours if isinstance(key, datetime.datetime))}


def _blocks(engine: CJPEngine, until: datetime.datetime) -> int:
    hours = [hour for hour in _hours(engine) if hour < until]
    return sum(1 for hour in hours if hour - QUARTER not in hours)


FRIDAY_7 = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(7))


@pytest.mark.parametrize("settings", [{}, WORK], ids=["no work", "work"])
@pytest.mark.parametrize("method", METHODS)
def test_off_is_the_plan_as_it_was(method: str, settings: dict) -> None:
    without, without_result = _plan(None, settings={"charging_method": method, **settings})
    off, off_result = _plan(0.0, settings={"charging_method": method, **settings})
    assert _hours(off) == _hours(without) and off.charging_plan == without.charging_plan
    assert off_result.states == without_result.states
    for result in (off_result, without_result):
        result.attributes["current_charging_rule"].pop("lookup")  # (when it was made, by the real clock)
    assert off_result.attributes == without_result.attributes
    assert off.blocks_plan is None and off.blocks_ledger is None


@pytest.mark.parametrize("method", METHODS)
def test_fewer_starts_for_the_same_charging_and_no_more_than_the_limit(method: str) -> None:
    settings = {"charging_method": method, **WORK}
    plain, _ = _plan(0.0, settings=settings, level=30)
    engine, result = _plan(5.0, settings=settings, level=30)
    plan = engine.blocks_plan
    assert plan["starts"] < plan["before"] and plan["extra"] <= 5.0
    assert _blocks(engine, FRIDAY_7) < _blocks(plain, FRIDAY_7)

    def total(car: CJPEngine, key: str, before: datetime.datetime) -> float:
        return sum(value[key] for hour, value in _hours(car).items() if hour < before)

    for key in ("kWh", "battery_level"):
        assert total(engine, key, FRIDAY_7) == pytest.approx(total(plain, key, FRIDAY_7), abs=0.1)
    assert total(engine, "Cost", FRIDAY_7) - total(plain, "Cost", FRIDAY_7) == pytest.approx(plan["extra"], abs=0.02)
    assert {hour: value for hour, value in _hours(engine).items() if hour >= FRIDAY_7} == {hour: value for hour, value in _hours(plain).items() if hour >= FRIDAY_7}
    # the level at the departure, the totals and the hours agree
    day, plain_day = engine.charging_plan[1], plain.charging_plan[1]
    assert day["battery_level_before_work_sum"] == plain_day["battery_level_before_work_sum"] and day["departure_shortfall"] is None
    assert engine.charge_hours["total_cost"] == pytest.approx(sum(value["Cost"] for value in _hours(engine).values()), abs=0.1)
    assert engine.charge_hours["total_kwh"] == pytest.approx(sum(value["kWh"] for value in _hours(engine).values()), abs=0.1)
    assert day["work_total_cost"] - plain_day["work_total_cost"] == pytest.approx(plan["extra"], abs=0.02)
    # no period gets more than the charger gives in it, and nothing is planned in the hours kept free before the departure
    assert all(value["kWh"] <= 11.04 / 4 + 0.01 for value in _hours(engine).values())
    assert all(hour in _hours(plain) for hour in _hours(engine) if FRIDAY_7 - datetime.timedelta(hours=2) <= hour < FRIDAY_7)
    # and the plan says so
    assert plan["total"] == plan["extra"], "nothing was given up before this plan"
    line = TEXTS["ui.cheap_grid_charge_hours.fewer_starts"].replace("{valuta}", "kr").format(starts=plan["starts"], before=plan["before"], extra=f"{max(plan['extra'], 0):.2f}")
    assert line.split(":")[0] in result.attributes["overview"]["overview"]


def test_a_higher_limit_never_gives_more_starts() -> None:
    plans = [_plan(limit, settings={"charging_method": "smart", **WORK}, level=30)[0] for limit in (0.3, 1.0, 3.0, 20.0)]
    starts = [_blocks(engine, FRIDAY_7) for engine in plans]
    assert starts == sorted(starts, reverse=True) and starts[-1] == 1
    for engine, limit in zip(plans, (0.3, 1.0, 3.0, 20.0)):
        assert engine.blocks_plan is None or engine.blocks_plan["extra"] <= limit + 0.1


def test_a_quiet_hour_is_not_used_for_it() -> None:
    quiet = {"quiet_hours": True, "quiet_hours_start": datetime.time(1, 0), "quiet_hours_end": datetime.time(3, 0)}
    engine, _ = _plan(50.0, settings={"charging_method": "smart", **WORK, **quiet}, level=30)
    assert engine.hour_rules().window is not None
    assert not [hour for hour in _hours(engine) if hour < FRIDAY_7 and 1 <= hour.hour < 3]


def test_prices_that_are_not_published_are_left_alone() -> None:
    """Before tomorrow's prices are out the plan stands on forecasts: nothing is moved for a guess."""
    def unpublished(snap) -> None:
        for attributes in (snap.attributes["sensor.price"], snap.price_data["attributes"]["sensor.price"]):
            if attributes["raw_tomorrow"]:
                attributes["forecast"] = attributes["raw_tomorrow"] + attributes["forecast"]
            attributes.update(raw_tomorrow=[], tomorrow_valid=False)

    settings = {"charging_method": "smart", **WORK}
    plain, _ = _plan(0.0, hour=10, settings=settings, level=30, change=unpublished)
    engine, _ = _plan(50.0, hour=10, settings=settings, level=30, change=unpublished)
    tomorrow = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time())
    night = {hour: value for hour, value in _hours(plain).items() if tomorrow <= hour < FRIDAY_7}
    assert night, "the scenario charges on a forecast price"
    assert {hour: value for hour, value in _hours(engine).items() if tomorrow <= hour < FRIDAY_7} == night


def test_the_sites_capacity_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """Periods the load balancing gives nothing in, and the smaller ones, are used for no more than they hold."""
    def amps(self, hour):
        return (0, 3) if hour.hour == 2 else (8, 3) if hour.hour == 3 else (16, 3)

    monkeypatch.setattr(CJPEngine, "hour_site_amps", amps)
    engine, _ = _plan(50.0, settings={"charging_method": "smart", **WORK}, level=30)
    hours = {hour: value for hour, value in _hours(engine).items() if hour < FRIDAY_7}
    assert hours and not [hour for hour in hours if hour.hour == 2]
    assert all(value["kWh"] <= 8 * 690 / 4000 + 0.01 for hour, value in hours.items() if hour.hour == 3)


def test_an_hour_the_user_chose_stays() -> None:
    chosen = datetime.datetime.combine(DAY, datetime.time(22))
    choice = {chosen.replace(tzinfo=TZ).astimezone(datetime.UTC): CHARGE}
    engine, _ = _plan(50.0, settings={"charging_method": "smart", **WORK}, level=30, prepare=lambda car: setattr(car, "hour_choices", choice))
    assert [hour for hour, value in _hours(engine).items() if value.get("chosen_hour")] == [chosen + index * QUARTER for index in range(4)]


def test_sun_hours_keep_their_room() -> None:
    """Nothing is moved into an hour with forecast sun, nor to before it."""
    periods = [_period(0, 1.1), _period(1, 0.9, 0.0, most=0.0, free=False), _period(2, 1.0, 3.0), _period(3, 2.0), _period(4, 1.0, 3.0)]
    assert fewest_blocks(periods, 0.0, False, 20.0, 2) == [0.0, 0.0, 3.0, 3.0, 0.0]


def test_a_charge_that_is_going_on_is_continued() -> None:
    running = {"status": "charging", "port": "on", "power": 11000}
    engine, _ = _plan(50.0, hour=1, settings={"charging_method": "smart", **{key.replace("friday", "thursday"): value for key, value in WORK.items()}}, level=30, **running)
    hours = list(_hours(engine))
    assert hours[0] == datetime.datetime.combine(DAY, datetime.time(1)), "it is not stopped to start again later"
    assert engine.blocks_plan is None or engine.blocks_plan["starts"] == 0


def test_a_failure_keeps_the_plan_of_the_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = {"charging_method": "smart", **WORK}
    plain, _ = _plan(0.0, settings=settings, level=30)

    def broken(*args, **kwargs):
        raise ValueError("broken")

    monkeypatch.setattr(blocks, "fewest_blocks", broken)
    engine, _ = _plan(5.0, settings=settings, level=30)
    assert _hours(engine) == _hours(plain) and engine.blocks_plan is None


# ---------------------------------------------------------------------- #
# the extra cost of a whole charge
# ---------------------------------------------------------------------- #


class _Ledger(blocks.PlannerBlocks):
    charger_plugged = True
    plugged_at: datetime.datetime | None = None

    def __init__(self, ledger: dict | None) -> None:
        self.blocks_ledger = ledger

    def plugged_in_since(self, moment: datetime.datetime) -> bool:
        return self.plugged_at is not None and self.plugged_at >= moment


def _rows(*bookings: tuple[int, float, float]) -> list:
    """(quarter, percent, cost) charged over the whole quarter."""
    return [[(T0 + index * QUARTER).isoformat(), (T0 + (index + 1) * QUARTER).isoformat(), percent, cost] for index, percent, cost in bookings]


def _ledger(**changes) -> dict:
    """6 % that the rules had in two quarters at 1.0 later, moved to the first two at 1.5."""
    return {
        "until": (T0 + datetime.timedelta(hours=7)).isoformat(), "leaves": True, "spent": 0.5, "at": T0.isoformat(), "drift": 0.0, "end": 6.0, "horizon": (T0 + datetime.timedelta(hours=7)).isoformat(), "inputs": 1, "begun": False,
        "rules": _rows((4, 3.0, 3.0), (6, 3.0, 3.0)), "plan": _rows((0, 3.0, 4.5), (1, 3.0, 4.5)), **changes,
    }


def test_what_is_given_up_is_counted_as_it_is_charged() -> None:
    """Each quarter charged at 1.5 and not at 1.0 gives up 1.5."""
    def later(left: float) -> list[Period]:
        return [_period(4, 1.0, min(left, 3.0)), _period(5, 1.0), _period(6, 1.0, max(left - 3.0, 0.0))]

    car = _Ledger(_ledger())
    assert car._blocks_spent(later(6.0), T0, 0.0) == 0.5
    assert car._blocks_spent(later(5.0), T0 + QUARTER / 3, 0.0) == pytest.approx(1.0)
    assert car._blocks_spent(later(3.0), T0 + QUARTER, 0.0) == pytest.approx(2.0)
    assert car._blocks_spent(later(0.0), T0 + 2 * QUARTER, 0.0) == pytest.approx(3.5)


def test_a_cheap_quarter_that_went_by_unused_is_given_up() -> None:
    """The rules had 3 % now at 1.0, the plan waits for a block later: the rules book the 3 % again, at 1.2."""
    car = _Ledger(_ledger(rules=_rows((0, 3.0, 3.0), (9, 3.0, 3.3)), plan=_rows((9, 3.0, 3.3), (10, 3.0, 3.6))))
    assert car._blocks_spent([_period(9, 1.1, 3.0), _period(10, 1.2, 3.0)], T0 + QUARTER, 0.0) == pytest.approx(0.5 + 0.6)
    # also when a cheaper quarter is there that the rules do not use (before the sun, at the top of the battery): the rules' price counts
    assert car._blocks_spent([_period(8, 0.2), _period(9, 1.1, 3.0), _period(10, 1.2, 3.0)], T0 + QUARTER, 0.0) == pytest.approx(0.5 + 0.6)


def test_only_what_the_moves_cost_is_counted() -> None:
    """What the rules pay themselves is not: a plan that was not changed gives nothing up, whatever it costs and whatever the prices become."""
    later = [_period(4, 5.0, 3.0), _period(5, 0.1)]
    assert _Ledger(_ledger(rules=[], plan=[]))._blocks_spent(later, T0 + 2 * QUARTER, 0.0) == 0.5
    same = _rows((0, 3.0, 9.0), (4, 3.0, 3.0))
    assert _Ledger(_ledger(rules=same, plan=_rows((0, 3.0, 9.0), (5, 3.0, 3.1))))._blocks_spent(later, T0 + QUARTER, 0.0) == 0.5
    # the charge grew and got dearer meanwhile: only the quarter that was moved counts
    grown = [_period(4, 1.0, 3.0), _period(5, 4.0, 3.0), _period(6, 4.0, 3.0)]
    assert _Ledger(_ledger())._blocks_spent(grown, T0 + QUARTER, 0.0) >= 0.5


def test_a_chosen_hour_is_no_room_for_the_rest() -> None:
    """3 % chosen at 0.10 and 6 % that can be moved at 1.00 cost 6.0 to buy: the chosen hour is used already."""
    periods = [_period(0, 0.1, 3.0, pinned=True, free=False), _period(1, 1.0, 3.0), _period(2, 1.0, 3.0), _period(3, 2.0)]
    assert cheapest_cost(periods, 6.0, 0.0) == pytest.approx(6.0)
    assert cheapest_cost(periods, 9.0, 0.0) == pytest.approx(12.0)


def test_the_count_starts_again_when_the_car_has_left() -> None:
    seven = T0 + datetime.timedelta(hours=7)
    car = _Ledger(_ledger(rules=[], plan=[]))
    assert car._blocks_spent([], seven + QUARTER, 0.0) == 0.5, "the departure has passed, and the car is still plugged in: the same charge"
    car.plugged_at = seven
    assert car._blocks_spent([], seven + QUARTER, 0.0) == 0.0, "it was away and is back"
    for plugged in (False, None):
        car = _Ledger(_ledger())
        car.charger_plugged = plugged
        assert car._blocks_spent([], seven, 0.0) == 0.0
    assert _Ledger(_ledger(leaves=False))._blocks_spent([], seven, 0.0) == 0.0, "no departure was ahead: a charge is a day"
    assert _Ledger(None)._blocks_spent([], T0, 0.0) == 0.0


def test_an_unplugged_car_gives_nothing_up() -> None:
    car = _Ledger(_ledger())
    car.charger_plugged = False
    assert car._blocks_spent([], T0 + QUARTER, 0.0) == 0.5


def test_the_whole_night_costs_no_more_than_the_limit() -> None:
    """The plan made again at every quarter of a night, each time from the level it has reached: in all at most the limit more
    than the cheapest periods, and fewer starts."""
    rnd = random.Random(5)
    prices = [round(1.0 + 0.3 * rnd.random(), 3) for _ in range(28)]
    limit, need, paid, charged, starts, on = 1.0, 30.0, 0.0, 0.0, 0, False
    car = _Ledger(None)
    cheapest = cheapest_cost([_period(index, price) for index, price in enumerate(prices)], need, 0.0)
    plain = sorted(sorted(range(28), key=lambda index: (prices[index], index))[:10])
    for step in range(28):
        now, left = T0 + step * QUARTER, need - charged
        periods = [_period(index, prices[index]) for index in range(step, 28)]
        base = cheapest_cost(periods, left, 0.0)
        for period in sorted(periods, key=lambda period: (period.price, period.start)):
            period.booked = period.booked_kwh = min(3.0, left - sum(other.booked for other in periods))
        spent = car._blocks_spent(periods, now, 0.0)
        before = [period.booked for period in periods]
        booked = fewest_blocks(periods, 0.0, on, base + limit - spent, count_starts(periods, before, 0.0, on)) if left > 0 and limit > spent else None
        car.blocks_ledger = car._new_ledger(periods, before, booked, 0.0, now, T0 + 28 * QUARTER, spent, 0.0, T0 + 28 * QUARTER, 1)
        booked = booked or before
        starts += booked[0] > 0 and not on
        on = booked[0] > 0
        paid += booked[0] * prices[step]
        charged += booked[0]
    assert charged == pytest.approx(need)
    assert cheapest <= paid <= cheapest + limit + 1e-6
    assert starts < sum(1 for index in plain if index - 1 not in plain)


def test_the_count_is_kept_over_a_restart() -> None:
    settings = {"charging_method": "smart", **WORK}
    engine, _ = _plan(5.0, settings=settings, level=30)
    stored = json.loads(json.dumps(engine._runtime_state()["blocks_ledger"]))
    assert stored["until"] == FRIDAY_7.isoformat() and valid_ledger(stored) == stored
    stored["spent"] = 5.0
    again = CJPEngine(const.build_config({**OPTIONS, "fewer_starts_max_cost": 5.0}), "cjp_test", TEXTS)
    now = datetime.datetime.combine(DAY, datetime.time(20))
    snap = _quarters(snapshot(now, settings=settings, level=30, **PLUGGED_IN))
    assert again.run_job(snap, again.startup, {"runtime": {"blocks_ledger": stored}}).error is None
    assert again.run_job(snap, again.charge_if_needed, True).error is None
    assert again.blocks_plan is None, "the whole amount is used: the cheapest periods from now on"
    assert again.blocks_ledger["spent"] == 5.0


@pytest.mark.parametrize("broken", [
    None, [], "x", {}, _ledger(spent="1"), _ledger(spent=-1.0), _ledger(spent=float("nan")), _ledger(spent=True), _ledger(until="soon"), _ledger(leaves=None), _ledger(rules=None), _ledger(drift=None), _ledger(horizon=None), _ledger(inputs=None), _ledger(begun=None),
    _ledger(at="2026-10-22T00:00:00+02:00"), _ledger(plan=[["x"]]), _ledger(plan=[[T0.isoformat(), T0.isoformat(), None, 1.0]]), _ledger(plan=None),
])
def test_a_broken_count_is_as_none(broken) -> None:
    assert valid_ledger(deepcopy(broken)) is None
    assert valid_ledger(_ledger()) == _ledger()


@pytest.mark.parametrize("value", [None, "", "2", True, float("nan"), float("inf"), -3.0])
def test_a_setting_that_is_no_amount_is_off(value) -> None:
    car = _Ledger(None)
    car.config = {"ev_car": {"fewer_starts_max_cost": value}}
    assert car.fewer_starts_max_cost() == 0.0


# ---------------------------------------------------------------------- #
# one plan, from what the rules booked to what becomes of it
# ---------------------------------------------------------------------- #


class _Car(_Ledger):
    """What the module asks of the engine, for a charge without a departure in its plan."""

    is_shadow = False
    kwh_trial = False
    kwh_connections: KwhConnections | None = None

    def __init__(self, periods: list[Period], *, limit: float = 1.0, running: bool = False, least_kwh: float = 0.0, ledger: dict | None = None, marks: dict | None = None) -> None:
        super().__init__(ledger)
        self.periods, self.running, self.least_kwh, self.dirty = periods, running, least_kwh, 0
        self.config = {"ev_car": {"fewer_starts_max_cost": limit}}
        self.hours = {
            period.start: {"Cost": round(period.booked_kwh * period.price, 2), "kWh": period.booked_kwh, "battery_level": period.booked, "Price": period.price, "ChargingAmps": 16, **(marks or {}).get(index, {"no_rule": True})}
            for index, period in enumerate(periods) if period.booked > 0.0
        }
        levels = ("battery_level_before_work", "battery_level_after_work", "battery_level_at_midnight")
        self.plan = {
            day: {"workday": False, "trip": False, "offday": False, "start_of_day": T0 + datetime.timedelta(days=day), **{key: [50.0] for key in levels}} for day in range(2)
        }

    def collect(self) -> dict[int, float]:
        """{quarter: percent} of the plan it becomes."""
        self.added = self.collect_blocks(self.plan, self.hours, {period.start: period.price for period in self.periods}, {}, (None, None))
        return {round((hour - T0) / QUARTER): row["battery_level"] for hour, row in sorted(self.hours.items())}

    now = staticmethod(lambda: T0)
    smart_charging_enabled = plan_disabled = staticmethod(lambda: False)
    battery_level = staticmethod(lambda: 0.0)
    hour_charging_amps = staticmethod(lambda hour: 16)
    _charging_now = lambda self: self.running  # noqa: E731
    _least_block_kwh = lambda self: self.least_kwh  # noqa: E731
    _block_periods = lambda self, *args: self.periods  # noqa: E731
    _block_inputs = lambda self, *args: self.inputs  # noqa: E731
    inputs = 1

    @staticmethod
    def cheap_price_check(average: list, prices: dict, price: float) -> list[bool]:
        return [price <= 0.5, price <= 0.25]

    def mark_dirty(self, name: str) -> None:
        self.dirty += 1


def _priced(prices: list[float], booked: dict[int, float], **kwargs) -> list[Period]:
    return [_period(index, price, booked.get(index, 0.0), **kwargs) for index, price in enumerate(prices)]


SAW = [1.0, 3.0, 0.9, 1.01, 0.9, 0.9]


def test_a_running_charge_the_rules_go_on_with_is_not_stopped() -> None:
    """The cheapest block is P2-P5, but the charger is charging in P0, as the rules also have it."""
    rules = {0: 3.0, 2: 3.0, 4: 3.0, 5: 3.0}
    assert list(_Car(_priced(SAW, rules)).collect()) == [2, 3, 4, 5], "nothing is going on: one block"
    car = _Car(_priced(SAW, rules), running=True)
    hours = car.collect()
    assert list(hours)[0] == 0 and hours[0] == 3.0 and len(hours) == 4 and car.blocks_plan["starts"] == 1
    # the rest of a period that is partly booked goes on too
    car = _Car(_priced(SAW, {0: 1.0, 2: 3.0, 4: 3.0}), running=True)
    assert 0 in car.collect()


def test_a_chosen_hour_costs_the_moves_nothing() -> None:
    chosen = _period(0, 0.1, 3.0, pinned=True, free=False)
    car = _Car([chosen, _period(1, 5.0), _period(2, 1.0, 3.0), _period(3, 1.2), _period(4, 1.0, 3.0), _period(5, 1.05)], limit=0.2)
    assert list(car.collect()) == [0, 4, 5]
    assert car.blocks_plan == {"starts": 2, "before": 3, "extra": 0.15, "total": 0.15} and car.blocks_ledger["spent"] == 0.0


def test_the_line_says_what_the_whole_charge_costs_extra() -> None:
    ledger = _ledger(at=(T0 - QUARTER).isoformat(), plan=[], rules=[])
    car = _Car(_priced(SAW[2:], {0: 3.0, 2: 3.0}), ledger=ledger)
    car.t = lambda key, **values: f"{key} {values['extra']}"
    car.collect()
    assert car.blocks_plan["extra"] == pytest.approx(0.0, abs=0.35) and car.blocks_plan["total"] == pytest.approx(0.5 + car.blocks_plan["extra"])
    assert f"{car.blocks_plan['total']:.2f}" in car.blocks_overview()[0]


@pytest.mark.parametrize(("left", "fits"), [(6.0, False), (6.04, False), (6.6, True)])
def test_the_kwh_limit_holds_for_the_moved_charging(left: float, fits: bool) -> None:
    """The dear quarters give less power, where the charging loss is larger: the same 6 % take 6.6 kWh there, not 6.0."""
    periods = [_period(0, 1.0, 3.0), _period(1, 9.0), _period(2, 1.0, 3.0), _period(3, 9.0), *(_period(index, 1.0, room=3.0) for index in (5, 6))]
    for period in periods[4:]:
        period.room = lambda level: (3.0, 3.3)
    car = _Car(periods, limit=2.0)
    car.kwh_connections = KwhConnections(T0, False, 20.0, left)
    hours = car.collect()
    assert list(hours) == ([5, 6] if fits else [0, 2])
    assert sum(row["kWh"] for row in car.hours.values()) <= left + 1e-6 and sum(hours.values()) == 6.0
    assert (car.blocks_plan is not None) is fits
    # the forecast sun has its part of the limit
    car = _Car(periods, limit=2.0)
    car.kwh_connections = KwhConnections(T0, False, 20.0, left, sun={0: 1.0})
    car.collect()
    assert car.blocks_plan is None


def test_no_crumbs() -> None:
    """A period with no more room than the rules' bound is not used, and no start is made for less than it."""
    periods = [_period(0, 1.0, 3.0), _period(1, 0.1, room=0.3), _period(2, 1.0, 3.0), _period(3, 1.0)]
    assert fewest_blocks(periods, 0.0, False, 20.0, 9, 0.35) == [0.0, 0.0, 3.0, 3.0]
    assert 0.3 in fewest_blocks(periods, 0.0, False, 6.0, 9, 0.2), "a larger one is"
    # 6.2 %: two full ones and a rest, which goes on a block and never makes a start
    periods = [_period(0, 1.0, 3.0), _period(1, 3.0), _period(2, 1.0, 3.0), _period(3, 3.0), _period(4, 1.0, 0.2)]
    for limit in (6.3, 7.0, 9.0, 30.0):
        booked = fewest_blocks(periods, 0.0, False, limit, 9, 0.35)
        assert booked is None or not any(0 < percent < 0.35 and not booked[index - 1] for index, percent in enumerate(booked))
    # a rest of less than a hundredth of a kWh is rounding, not an hour of its own
    periods = [_period(0, 1.0, 3.005), _period(1, 1.0), _period(2, 1.0, 3.0)]
    assert [round(percent, 3) for percent in fewest_blocks(periods, 0.0, False, 20.0, 2, 0.35)] in ([3.0, 3.005, 0.0], [0.0, 3.0, 3.005])


WORK_MARK = {"first_workday_preparation": True}


def test_the_marks_of_the_charging_that_is_moved_go_with_it() -> None:
    """The departure's charge at 1.0 and a cheap top-up at 0.4 are collected in a block at 0.5 and 0.6."""
    periods = _priced([1.0, 5.0, 0.4, 0.5, 0.6], {0: 3.0, 2: 3.0})
    marks = {0: WORK_MARK, 2: {"under_min_avg_price": True}}
    car = _Car(periods, marks=marks)
    assert list(car.collect()) == [2, 3]
    cheap, moved = car.hours.values()
    assert cheap["under_min_avg_price"] and "first_workday_preparation" not in cheap, "it has what it had"
    assert moved["first_workday_preparation"] and "under_min_avg_price" not in moved, "the departure's charge was not booked for its price"
    # a cheap charge that is moved to a dear quarter is not cheap any more, one moved to another cheap quarter is, but no cheaper than it was
    for price, expected in ((0.6, {"no_rule"}), (0.5, {"under_min_avg_price"}), (0.2, {"under_min_avg_price"})):
        car = _Car(_priced([0.4, 5.0, 0.4, price, 9.0], {0: 3.0, 2: 3.0}), limit=3.0, marks={0: {"under_min_avg_price": True}, 2: WORK_MARK})
        assert list(car.collect()) == [2, 3]
        assert {mark for mark, value in car.hours[T0 + 3 * QUARTER].items() if value is True} == expected


def test_the_warnings_follow_the_charging_that_is_moved() -> None:
    """The departure's charge at 00:00 becomes a block from 00:30: the car that is not plugged in, and the charger that does not answer, are still told."""
    def moved(marks: dict, price: float = 1.0) -> dict:
        car = _Car(_priced([1.0, 5.0, 1.0, price], {0: 3.0, 2: 3.0}), limit=5.0, marks=marks)
        assert list(car.collect()) == [2, 3]
        return car.hours

    plan = {0: _plan_day(work_goto=T0 + datetime.timedelta(hours=7))}
    now = T0 - datetime.timedelta(minutes=10)
    hours = moved({0: WORK_MARK, 2: {"under_min_avg_price": True}})
    car = Car(now, level=40)
    _notify(car, now, plan, hours, level=40)
    assert len(car.titled(PLUG_IN)) == 1
    car = Car(now, level=40, **UNAVAILABLE)

    def offline() -> None:
        car.engine.charging_plan, car.engine.charge_hours = plan, hours
        car.engine._notice_charger_offline(car.engine.now())

    _job(car, now, offline)
    assert len(car.titled(OFFLINE)) == 1
    # a cheap top-up alone: nothing about a departure, and the message of cheap power only while it is cheap
    for marks, price, sent in (({0: {"under_min_avg_price": True}, 2: {"no_rule": True}}, 2.0, 0), ({0: {"no_rule": True}, 2: {"under_min_avg_price": True}}, 1.0, 1)):
        car = Car(now, level=40)
        hours = moved(marks, price)
        _notify(car, now, plan, hours, level=40)
        assert not car.titled(PLUG_IN)
        car.engine._price_interval = lambda moment: (moment + QUARTER, 1.0)
        _cheap(car, now, hours, level=40)
        assert len(car.titled(CHEAP)) == sent


def test_the_hours_a_departure_charge_is_moved_to_are_for_the_departure() -> None:
    settings = {"charging_method": "smart", **WORK}
    plain, _ = _plan(0.0, settings=settings, level=30)
    engine, _ = _plan(5.0, settings=settings, level=30)

    def for_work(car: CJPEngine) -> dict[datetime.datetime, bool]:
        return {hour: any(key.endswith("workday_preparation") for key in row) for hour, row in _hours(car).items() if hour < FRIDAY_7}

    rules, hours = for_work(plain), for_work(engine)
    assert any(rules[hour] for hour in rules if hour not in hours), "the scenario empties an hour for the departure"
    assert all(hours[hour] for hour in hours if hour not in rules) and set(hours) - set(rules)


TOMORROW = T0 + datetime.timedelta(days=1)
# 3 % was moved ahead and charged until T0; the rules had it at 00:30
AHEAD = {"at": (T0 - QUARTER).isoformat(), "rules": _rows((2, 3.0, 3.0)), "plan": _rows((-1, 3.0, 3.0)), "until": TOMORROW.isoformat(), "horizon": TOMORROW.isoformat()}
LATER = {**AHEAD, "rules": AHEAD["plan"], "plan": AHEAD["rules"]}


def _leaves_tomorrow(ledger: dict, *, level: float = 3.0, prices=(1.0, 1.1, 0.9, 2.0, 0.9), rules=None, **kwargs) -> _Car:
    car = _Car(_priced(list(prices), rules or {2: 3.0, 4: 3.0}), limit=5.0, ledger=ledger, **kwargs)
    car.battery_level = lambda: level
    car.plan[1].update(workday=True, work_goto=TOMORROW)
    return car


def test_a_charge_that_was_moved_is_not_moved_again_when_the_rules_book_it_once_more() -> None:
    """A cheap hour the rules book whatever the level is: its charge was moved ahead and charged, and they book it again."""
    car = _leaves_tomorrow(_ledger(**AHEAD, end=9.0))
    assert list(car.collect()) == [1, 2] and car.blocks_ledger["drift"] == 0.0, "the rules end at the level they had: they left the moved charge out"
    car = _leaves_tomorrow(_ledger(**AHEAD, end=6.0))
    assert list(car.collect()) in ([2, 3], [3, 4]) and car.blocks_ledger["drift"] == pytest.approx(3.0), "not ahead once more, only later"
    car = _leaves_tomorrow(_ledger(**AHEAD, end=6.0) | {"plan": [], "rules": []})
    car.collect()
    assert car.blocks_ledger["drift"] == 0.0, "the rules' own change is not the moves'"
    # put off, and then not booked again: nothing more is put off
    car = _leaves_tomorrow(_ledger(**LATER, end=9.0), level=0.0)
    assert list(car.collect()) == [1, 2] and car.blocks_ledger["drift"] == pytest.approx(-3.0)


def test_what_the_rules_change_themselves_is_not_taken_for_a_moved_charge() -> None:
    """A longer drive, a new price or an hour the user chose between the two plans. And no more than what was moved can come from moving it."""
    car = _leaves_tomorrow(_ledger(**AHEAD, end=6.0))
    car.inputs = 2
    assert list(car.collect()) == [1, 2] and car.blocks_ledger["drift"] == 0.0 and car.blocks_ledger["inputs"] == 2
    car = _leaves_tomorrow(_ledger(**AHEAD, end=-30.0))
    car.collect()
    assert car.blocks_ledger["drift"] == pytest.approx(3.0)


def test_the_rules_inputs_are_seen() -> None:
    """The number changes with what the plan is made by, and not by itself from one plan to the next."""
    def inputs(car: CJPEngine) -> int:
        return car.blocks_ledger["inputs"]

    settings = {"charging_method": "smart", **WORK}
    engine, _ = _plan(5.0, settings=settings, level=30)
    first = inputs(engine)

    def again(minutes: int, change=None, level: float = 30, **more) -> int:
        snap = _quarters(snapshot(datetime.datetime.combine(DAY, datetime.time(20, minutes)), settings={**settings, **more}, level=level, **PLUGGED_IN))
        if change:
            change(snap)
            assert engine.run_job(snap, engine.price_update).error is None
        assert engine.run_job(snap, engine.charge_if_needed, True).error is None
        return inputs(engine)

    assert again(5) == again(10, level=32) == first
    assert again(15, workday_distance_needed_friday=200.0) != first
    assert again(20, min_daily_battery_level=45.0) != first
    assert again(25) == first

    def dearer(snap) -> None:
        for row in snap.price_data["attributes"]["sensor.price"]["raw_tomorrow"]:
            row["price"] += 0.5

    dear = again(30, dearer)
    assert dear != first

    def forecast(snap) -> None:
        dearer(snap)
        for row in snap.price_data["attributes"]["sensor.price"]["forecast"]:
            row["price"] += 0.5

    assert again(31, forecast) == dear, "new every hour: what it changes is counted"
    engine.hour_choices = {datetime.datetime.combine(DAY, datetime.time(23), TZ).astimezone(datetime.UTC): CHARGE}
    assert again(35) != dear


def _charging(options: dict, settings: dict, steps: int = 3) -> tuple[list[float], list[dict]]:
    """The level the plan used and the ledger it left, a plan every quarter of a charge at 11 kW from 00:00. The settings the engine
    changes are kept, as the coordinator does. The car itself says 30 % all the time."""
    engine = CJPEngine(const.build_config({**OPTIONS, "fewer_starts_max_cost": 5.0, **options}), "cjp_test", TEXTS)
    settings, levels, ledgers = {"charging_method": "smart", **WORK, **settings}, [], []
    for step in range(-1, steps):
        now = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(0)) + step * QUARTER
        snap = _quarters(snapshot(now, settings=settings, level=30, **({"status": "charging", "port": "on", "power": 11000} if step >= 0 else PLUGGED_IN)))
        snap.states["sensor.charger_kwh"] = str(2.75 * max(step, 0))
        snap.buffers = {"sensor.charger_power": [((now - datetime.timedelta(minutes=minutes)).replace(tzinfo=TZ).timestamp(), "11000") for minutes in (30, 15, 1)]}
        jobs = [(engine.startup, {})] if step < 0 else []
        for job in [*jobs, (engine.publish_simulated_battery_level,), (engine.charge_trigger,)]:
            result = engine.run_job(snap, *job)
            assert result.error is None, result.error
            settings.update(result.settings)
        levels.append(settings["battery_level"])
        ledgers.append(engine.blocks_ledger)
    return levels, ledgers


@pytest.mark.parametrize(("options", "settings"), [
    (VIRTUAL, {"battery_level": 30.0, "estimated_total_range": 300.0}), ({"simulate_battery_level_while_charging": True}, {}),
], ids=["no car integration", "simulated level"])
def test_the_level_the_engine_counts_is_no_new_input(options: dict, settings: dict) -> None:
    """The engine writes the level it counts in number.<prefix>_battery_level while it charges: the level would else never be followed."""
    levels, ledgers = _charging(options, settings)
    assert levels[-1] > levels[1] + 3.0, "the scenario counts the level"
    assert len({ledger["inputs"] for ledger in ledgers[1:]}) == 1


def test_every_setting_the_plan_reads_is_an_input(monkeypatch: pytest.MonkeyPatch) -> None:
    """A setting the plan is taught to read must be in PLAN_SETTINGS, or here."""
    read: set[str] = set()

    class Settings(dict):
        """Also what is asked for and is not there: a switch of a car, solar or a Powerwall is not in the default settings."""

        def __getitem__(self, key):
            read.add(key)
            return super().__getitem__(key)

        def get(self, key, default=None):
            read.add(key)
            return super().get(key, default)

        def __contains__(self, key):
            read.add(key)
            return super().__contains__(key)

    real = CJPEngine.cheap_grid_charge_hours

    def plan(self, *args, **kwargs):
        settings, self._snap.settings = self._snap.settings, Settings(self._snap.settings)
        try:
            return real(self, *args, **kwargs)
        finally:
            self._snap.settings = settings

    monkeypatch.setattr(CJPEngine, "cheap_grid_charge_hours", plan)
    trip = {"trip_date_time": FRIDAY_7 + datetime.timedelta(hours=40), "trip_homecoming_date_time": FRIDAY_7 + datetime.timedelta(hours=50), "trip_range_needed": 200.0}
    for method in METHODS:
        for settings in ({}, trip, {"quiet_hours": True, "learn_departure_time": True, "temperature_efficiency": True}):
            _plan(5.0, settings={"charging_method": method, **WORK, **settings}, level=30)
    # the level, and the switches that stop the plan or only choose the model of the consumption
    others = {"battery_level", "allow_manual_charging_now", "allow_manual_charging_solar", "auto_forecast_type"}
    missing = {key for key in read - others if key not in blocks.PLAN_SETTINGS and not key.startswith(tuple(key for key in blocks.PLAN_SETTINGS if key.endswith("_")))}
    assert len(read) > 15 and not missing


def test_the_level_is_followed_after_a_departure_the_car_stayed_for() -> None:
    """The count is still the old charge's, and the level the rules end at is followed to the next departure."""
    passed = (T0 - datetime.timedelta(hours=1)).isoformat()
    car = _leaves_tomorrow(_ledger(**{**AHEAD, "until": passed, "horizon": passed}, end=6.0))
    car.collect()
    ledger = car.blocks_ledger
    assert ledger["until"] == passed and ledger["horizon"] == TOMORROW.isoformat() and ledger["drift"] == 0.0 and ledger["end"] == 9.0, "a new level to follow"
    car = _leaves_tomorrow(_ledger(**{**AHEAD, "until": passed}, end=6.0))
    assert list(car.collect()) in ([2, 3], [3, 4]) and car.blocks_ledger["drift"] == pytest.approx(3.0)


def test_the_level_is_followed_without_a_departure_ahead() -> None:
    horizon = T0 + datetime.timedelta(hours=20)
    car = _Car(_priced([1.0, 1.1, 0.9, 2.0, 0.9], {2: 3.0, 4: 3.0}), limit=5.0, ledger=_ledger(**{**AHEAD, "until": horizon.isoformat(), "horizon": horizon.isoformat(), "leaves": False}, end=3.0))
    assert list(car.collect()) in ([2, 3], [3, 4])
    assert car.blocks_ledger["drift"] == pytest.approx(3.0) and car.blocks_ledger["horizon"] == horizon.isoformat(), "the same moment, not a day from each plan"


def test_a_running_block_of_the_moved_plan_is_charged_to_its_end() -> None:
    """The rules have nothing now, and the level says that nothing more is to be moved ahead: what is charging is not stopped for that."""
    plan = {**AHEAD, "plan": _rows((-1, 3.0, 3.0), (0, 3.0, 3.0), (1, 3.0, 3.3))}
    prices, rules = (1.0, 1.1, 5.0, 0.9, 5.0, 0.9), {3: 3.0, 5: 3.0}
    assert list(_leaves_tomorrow(_ledger(**plan, end=6.0), prices=prices, rules=rules).collect()) == [3, 5], "not charging: the rules' plan"
    car = _leaves_tomorrow(_ledger(**plan, end=6.0), prices=prices, rules=rules, running=True)
    assert list(car.collect()) == [0, 1] and car.blocks_ledger["drift"] == pytest.approx(3.0)
    # also when going on saves no start against the rules' plan, as the chosen hour has one of its own
    def chosen() -> list[Period]:
        return [_period(0, 1.0), _period(1, 9.0), _period(2, 0.9, 3.0), _period(3, 0.1, 3.0, pinned=True, free=False)]

    going = _ledger(at=(T0 - QUARTER).isoformat(), rules=_rows((2, 3.0, 2.7)), plan=_rows((-1, 3.0, 3.0), (0, 3.0, 3.0)))
    car = _Car(chosen(), ledger=going, running=True)
    assert list(car.collect()) == [0, 3]
    assert list(_Car(chosen(), ledger=going).collect()) == [2, 3]
    rules = _ledger(at=(T0 - QUARTER).isoformat(), rules=_rows((-1, 3.0, 3.0), (2, 3.0, 2.7)), plan=_rows((-1, 3.0, 3.0), (0, 3.0, 3.0)))
    assert list(_Car(chosen(), ledger=rules, running=True).collect()) == [2, 3], "the rules' own charge ends where theirs does"


def test_the_quarter_that_is_charging_is_finished_when_the_rules_book_a_part_of_it() -> None:
    """The moves began it for 3 %, the rules now have 1 % in it, and the amount is used up: it is not broken off after the 1 %."""
    plan = {**AHEAD, "plan": _rows((-1, 3.0, 3.0), (0, 3.0, 3.0))}
    prices, rules = (1.0, 1.1, 5.0, 0.9, 5.0, 0.9), {0: 1.0, 3: 3.0, 5: 2.0}
    car = _leaves_tomorrow(_ledger(**plan, end=6.0, spent=5.0), prices=prices, rules=rules, running=True)
    hours = car.collect()
    assert hours[0] == 3.0 and sum(hours.values()) == pytest.approx(6.0)
    assert _leaves_tomorrow(_ledger(**plan, end=6.0, spent=5.0), prices=prices, rules=rules).collect()[0] == 1.0, "not charging: the rules' plan"


@pytest.mark.parametrize("limit", [5.0, 0.5])
def test_a_running_block_goes_on_where_no_whole_periods_fit(limit: float) -> None:
    """The quarter that is charging has 1.2 % left and the rules' later quarters are full: nothing may be charged more ahead than that, and
    nothing later than the rules do below the daily minimum. The last quarter then gives the 1.2 %. Also when the amount is used up."""
    def later() -> list[Period]:
        periods = [_period(index, 1.0, 3.0 if index in (2, 4, 6) else 0.0) for index in range(7)]
        periods[0].room = lambda level: (1.2, 1.2)
        charged = 0.0
        for period in periods:
            charged += period.booked
            period.least = charged
        return periods

    plan = {"at": (T0 - QUARTER).isoformat(), "rules": _rows((2, 3.0, 3.0)), "plan": _rows((-1, 3.0, 3.0), (0, 1.2, 1.2)), "end": 7.0}
    car = _Car(later(), limit=limit, ledger=_ledger(**plan), running=True)
    hours = car.collect()
    assert hours == {0: 1.2, 2: 3.0, 4: 3.0, 6: 1.8}
    assert car.blocks_ledger["drift"] > blocks.MAX_DRIFT and car.blocks_plan["extra"] == 0.0
    assert list(_Car(later(), limit=limit, ledger=_ledger(**plan)).collect()) == [2, 4, 6], "not charging: the rules' plan"


def _again(car: _Car, rules: dict[int, float], now: datetime.datetime, *, first: int = 0, running: bool = True, prices=(1.0, 1.1, 5.0, 0.9, 5.0, 0.9)) -> tuple[list[int], _Car]:
    """The next plan of the same charge, at now: the quarters it charges in."""
    step = _leaves_tomorrow(car.blocks_ledger, prices=prices, rules=rules, running=running)
    step.periods = step.periods[first:]
    step.now = lambda: now
    return list(step.collect()), step


@pytest.mark.parametrize("plans", [2, 3])
def test_a_running_block_is_charged_to_its_end_however_often_it_is_planned(plans: int) -> None:
    """A changed setting or the load balancing makes plans right after each other: nothing was charged between them."""
    plan = {**AHEAD, "plan": _rows((-1, 3.0, 3.0), (0, 3.0, 3.0), (1, 3.0, 3.3))}
    rules = {3: 3.0, 5: 3.0}
    car = _leaves_tomorrow(_ledger(**plan, end=6.0), prices=(1.0, 1.1, 5.0, 0.9, 5.0, 0.9), rules=rules, running=True)
    assert list(car.collect()) == [0, 1]
    for index in range(1, plans):
        hours, car = _again(car, rules, T0 + datetime.timedelta(seconds=10 * index))
        assert hours == [0, 1]
    # also when the rules book the quarter themselves in one of the plans, as it is cheap, and not in the next one
    hours, car = _again(car, {0: 3.0, 5: 3.0}, T0 + datetime.timedelta(minutes=5))
    assert hours[0] == 0 and car.blocks_ledger["begun"] is True
    hours, car = _again(car, rules, T0 + datetime.timedelta(minutes=5, seconds=10))
    assert hours[0] == 0 and car.blocks_ledger["begun"] is True
    # and it ends: the charger stopped, the block is over, or the car was unplugged
    assert _again(car, rules, T0 + datetime.timedelta(minutes=6), running=False)[1].blocks_ledger["begun"] is False
    hours, after = _again(car, rules, T0 + 2 * QUARTER, first=2)
    assert hours == [3, 5] and after.blocks_ledger["begun"] is False


def test_a_part_that_is_charged_is_not_charged_again() -> None:
    """The last quarter of the block was booked for a third of it, and that is charged: the block is over."""
    rows = [[T0.isoformat(), (T0 + QUARTER / 3).isoformat(), 1.0, 1.0]]
    car = _leaves_tomorrow(_ledger(**{**AHEAD, "at": T0.isoformat(), "plan": rows}, end=6.0, begun=True), rules={3: 3.0, 4: 3.0}, running=True)
    car.now = lambda: T0 + QUARTER / 2
    assert car._block_going_on(car.periods, car.now(), 3.0) == []
    car.now = lambda: T0 + QUARTER / 6
    assert car._block_going_on(car.periods, car.now(), 3.0) == [pytest.approx(0.5)]


def test_a_used_amount_ends_a_going_block_after_the_quarter_that_is_charging() -> None:
    """The block is dearer than what the rules book instead, and nothing is left of the amount: only the quarter that is charging goes on."""
    plan = {**AHEAD, "plan": _rows((-1, 3.0, 3.0), (0, 3.0, 4.5), (1, 3.0, 4.5))}
    car = _leaves_tomorrow(_ledger(**plan, end=6.0, spent=5.0), prices=(1.5, 1.5, 5.0, 0.9, 5.0, 0.9), rules={3: 3.0, 5: 3.0}, running=True)
    hours = list(car.collect())
    assert hours[0] == 0 and 1 not in hours and len(hours) == 2


def test_a_going_block_leaves_the_sun_its_room() -> None:
    """New forecast sun in the quarters after it: the charge ahead is taken from what the rules had before the sun, and a block that would
    take the sun's room ends after the quarter that is charging. That one is not broken off, whatever the sun is."""
    def goes_on(periods: list[Period], block: list[float]) -> list[float]:
        return blocks.goes_on(periods, block, 0.0, 20.0, [period.most for period in periods])

    def periods(rules: dict[int, float], sun: int, now_too: bool = False) -> list[Period]:
        result = [_period(index, 1.0, rules.get(index, 0.0)) for index in range(7)]
        charged = 0.0
        for index, period in enumerate(result):
            charged += period.booked
            if index == sun or (now_too and index == 0):
                period.free, period.sun, period.most = False, True, charged
        return result

    before = {1: 3.0, 3: 3.0, 6: 3.0}
    assert goes_on(periods(before, 4), [3.0]) == [3.0, 3.0, 0.0, 0.0, 0.0, 0.0, 3.0]
    # nothing is booked before the sun that can be left out
    late = {5: 3.0, 6: 3.0}
    assert goes_on(periods(late, 3), [3.0, 3.0]) == [3.0, 0.0, 0.0, 0.0, 0.0, 3.0, 0.0]
    plan = {**AHEAD, "plan": _rows((-1, 3.0, 3.0), (0, 3.0, 3.0), (1, 3.0, 3.0))}
    car = _leaves_tomorrow(_ledger(**plan, end=6.0), prices=[1.0] * 7, rules=late, running=True)
    car.periods = periods(late, 3, now_too=True)
    hours = car.collect()
    assert hours[0] == 3.0 and sorted(hours)[1] > 3, "the sun came in the quarter that is charging: only that one is charged to its end"


@pytest.mark.parametrize(("spent", "plugged"), [(0.5 + 4.5, True), (0.5, False)])
def test_a_failure_leaves_a_count_that_is_right_for_the_rules_plan(monkeypatch: pytest.MonkeyPatch, spent: float, plugged: bool) -> None:
    """What the moved plan had charged is counted in full, and nothing of it is taken for charging after the failure."""
    def broken(self, *args):
        raise KeyError("broken")

    monkeypatch.setattr(_Car, "_block_rows", broken)
    monkeypatch.setattr(_Car, "now", lambda self: T0 + QUARTER)
    periods = [_period(index, 1.0, 3.0 if index in (2, 4) else 0.0) for index in range(1, 6)]
    car = _Car(periods, limit=9.0, ledger=_ledger())
    car.charger_plugged = plugged
    car.collect()
    ledger = car.blocks_ledger
    assert ledger["plan"] == ledger["rules"] == [] and ledger["spent"] == spent and ledger["at"] == (T0 + QUARTER).isoformat()
    assert valid_ledger(ledger) == ledger and car.dirty and car.blocks_plan is None
    monkeypatch.setattr(_Car, "now", lambda self: T0 + 4 * QUARTER)
    assert car._blocks_spent(periods, T0 + 4 * QUARTER, 0.0) == spent
    # a count that cannot be read at all is as none
    car = _Car(periods, ledger={"plan": 3})
    car.collect()
    assert car.blocks_ledger is None


@pytest.mark.parametrize("step", ["_block_rows", "_block_levels", "_new_ledger", "_blocks_on_the_row"])
def test_a_failure_after_the_search_keeps_the_whole_plan(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    settings = {"charging_method": "smart", **WORK}
    plain, _ = _plan(0.0, settings=settings, level=30)
    real, called = getattr(CJPEngine, step), []

    def broken(self, *args):
        called.append(step)
        (real(self, *args) if step in ("_block_rows", "_new_ledger") else real(*args))
        raise KeyError("broken")

    monkeypatch.setattr(blocks.PlannerBlocks, step, broken)
    engine, _ = _plan(5.0, settings=settings, level=30)
    assert called and _hours(engine) == _hours(plain) and engine.charging_plan == plain.charging_plan
    assert engine.blocks_plan is None and engine.charge_hours["total_cost"] == plain.charge_hours["total_cost"]


def test_the_level_at_midnight_follows_a_move_over_midnight(monkeypatch: pytest.MonkeyPatch) -> None:
    last = T0 + datetime.timedelta(days=1) - QUARTER
    evening = {"start": last, "end": last + QUARTER}
    periods = [_period(0, 1.0, 3.0, **evening), *(_period(index, 1.0 if index > 97 else 9.0, 3.0 if index == 99 else 0.0) for index in range(97, 101))]
    monkeypatch.setattr(_Car, "now", lambda self: T0 + datetime.timedelta(hours=20))
    car = _Car(periods)
    assert list(car.collect()) == [98, 99] and car.blocks_plan["starts"] == 1
    today, tomorrow = car.plan[0], car.plan[1]
    assert today["battery_level_at_midnight"] == [50.0, -3.0] and sum(tomorrow["battery_level_at_midnight"]) == 50.0
    assert sum(today["battery_level_after_work"]) == 47.0 and sum(tomorrow["battery_level_before_work"]) == 47.0
    assert sum(tomorrow["battery_level_after_work"]) == 50.0
    # before work is counted in the midnight before it, as the rules do: the level at the departure is as it was
    car = _Car(periods)
    car.plan[1].update(workday=True, work_goto=T0 + datetime.timedelta(days=1, hours=7))
    car.collect()
    assert sum(car.plan[0]["battery_level_at_midnight"]) == 50.0 and sum(car.plan[1]["battery_level_before_work"]) == 50.0


# ---------------------------------------------------------------------- #
# the periods it is moved between
# ---------------------------------------------------------------------- #


def _watched(monkeypatch: pytest.MonkeyPatch) -> list[list[Period]]:
    """The periods each plan has, as the engine makes them."""
    seen, real = [], CJPEngine._block_periods

    def periods(self, *args):
        seen.append(real(self, *args))
        return seen[-1]

    monkeypatch.setattr(CJPEngine, "_block_periods", periods)
    return seen


def _done(hours: dict, until: datetime.datetime) -> float:
    return sum(row["battery_level"] for hour, row in hours.items() if hour < until)


@pytest.mark.parametrize("hour", [3, 5, 7])
def test_nothing_is_put_off_in_the_hours_before_the_departure(monkeypatch: pytest.MonkeyPatch, hour: int) -> None:
    """Departure 07:40, and 2 hours are kept free before it: from 05:00 nothing is charged later than the rules have it."""
    seen = _watched(monkeypatch)
    work = {key.replace("friday", "thursday"): value for key, value in WORK.items()} | {"workday_departure_thursday": datetime.time(7, 40)}
    settings = {"charging_method": "smart", **work}
    plain, _ = _plan(0.0, hour=hour, settings=settings, level=45)
    engine, _ = _plan(50.0, hour=hour, settings=settings, level=45)
    leaves = datetime.datetime.combine(DAY, datetime.time(7, 40))
    rules, hours = _hours(plain), _hours(engine)
    assert any(start < leaves for start in rules)
    for quarter in range(12):
        moment = datetime.datetime.combine(DAY, datetime.time(5)) + quarter * QUARTER
        assert _done(hours, moment) >= _done(rules, moment) - 0.1, moment
    charged = 0.0
    for period in seen[-1]:
        charged += period.booked
        if period.end >= leaves.replace(hour=5, minute=0):
            assert period.least == charged, (period.start, "whatever the money, no less than the rules have by then")
    if hour == 7:
        before, last = seen[-1][-2:]
        assert last.start == leaves.replace(minute=30) and last.room(50.0)[1] == pytest.approx(before.room(50.0)[1] * 10 / 15), "the car leaves after 10 minutes"


def test_sun_hours_of_the_plan_are_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """The forecast sun from 10 to 14: the real periods there are no room, what is booked in them stays, and nothing more is charged before it."""
    seen = _watched(monkeypatch)
    sun = {datetime.datetime.combine(DAY, datetime.time(hour)): (4.0, 0.4) for hour in range(10, 14)}
    monkeypatch.setattr(CJPEngine, "get_solar_kwh_forecast", lambda self: sun)
    options = {"production_entity_id": "sensor.solar"}
    settings = {"charging_method": "smart", "solar_charging": True, **WORK}
    plain, _ = _plan(0.0, hour=8, settings=settings, options=options, level=40)
    engine, _ = _plan(50.0, hour=8, settings=settings, options=options, level=40)
    sunny = [period for period in seen[-1] if 10 <= period.start.hour < 14 and period.start.date() == DAY]
    assert len(sunny) == 16 and not any(period.free for period in sunny) and all(period.most <= sum(p.booked for p in seen[-1] if p.start < period.end) for period in sunny)
    rules, hours = _hours(plain), _hours(engine)
    ten, two = (datetime.datetime.combine(DAY, datetime.time(hour)) for hour in (10, 14))
    assert {hour: row for hour, row in hours.items() if ten <= hour < two} == {hour: row for hour, row in rules.items() if ten <= hour < two}
    assert _done(hours, ten) <= _done(rules, ten) + 0.1
    assert engine.charging_plan[0]["solar_prediction_sum"] == plain.charging_plan[0]["solar_prediction_sum"] > 0.0


def test_the_part_of_a_trip_above_the_max_level_stays() -> None:
    goto = datetime.datetime.combine(DAY + datetime.timedelta(days=1), datetime.time(9))
    settings = {
        "charging_method": "smart", "trip_date_time": goto, "trip_homecoming_date_time": goto + datetime.timedelta(hours=8), "trip_range_needed": 400.0,
    }
    plain, _ = _plan(0.0, settings=settings, level=60)
    engine, _ = _plan(50.0, settings=settings, level=60)
    assert plain.charging_plan[1]["trip_battery_level_above_max"] > 0.0
    rows = {hour: row for hour, row in _hours(plain).items() if hour < goto and row.get("trip")}
    assert rows and all(_hours(engine)[hour] == row for hour, row in rows.items())


def test_a_full_charge_stays() -> None:
    settings = {"charging_method": "fremsynet", "full_charge_recommended": 7.0}
    old = {"runtime": {"sensors": {"last_full_charge": datetime.datetime.combine(DAY - datetime.timedelta(days=10), datetime.time(8))}}}
    plain, _ = _plan(0.0, settings=settings, level=60, databases=old)
    engine, _ = _plan(50.0, settings=settings, level=60, databases=old)
    rows = {hour: row for hour, row in _hours(plain).items() if row.get("battery_health")}
    assert rows and all(_hours(engine).get(hour) == row for hour, row in rows.items())
    assert [hour for hour, row in _hours(engine).items() if row.get("battery_health")] == list(rows)


@pytest.mark.parametrize("day", [datetime.date(2026, 10, 24), datetime.date(2027, 3, 27)], ids=["autumn", "spring"])
def test_the_night_the_clock_changes(day: datetime.date) -> None:
    """02:00 comes twice, or not at all: the same charge before the departure, in fewer blocks, each period once and no fuller than it is."""
    settings = {"charging_method": "smart", "workplan_charging": True, "workday_sunday": True, "workday_departure_sunday": datetime.time(7), "workday_distance_needed_sunday": 120.0}
    plain, _ = _plan(0.0, day=day, settings=settings, level=30)
    engine, _ = _plan(5.0, day=day, settings=settings, level=30)
    leaves = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(7))
    assert engine.blocks_plan["starts"] < engine.blocks_plan["before"] and engine.blocks_plan["extra"] <= 5.0
    assert _done(_hours(engine), leaves) == pytest.approx(_done(_hours(plain), leaves), abs=0.1)
    assert all(row["kWh"] <= 11.04 / 4 + 0.01 for row in _hours(engine).values())


# ---------------------------------------------------------------------- #
# a whole night in the engine
# ---------------------------------------------------------------------- #


def _night(limit: float, *, settings: dict, level: float = 30.0, choice: dict | None = None, prices=None, until: datetime.datetime = FRIDAY_7, every: int = 2) -> tuple[float, int, float, CJPEngine]:
    """A plan every `every` quarters from 22:00, and the car charges as it says: (cost, starts, level at the end, engine)."""
    engine = CJPEngine(const.build_config({**OPTIONS, "fewer_starts_max_cost": limit}), "cjp_test", TEXTS)
    engine.comparison_plan = lambda: None  # (a second plan each time, of no use here)
    now, cost, starts, on, first = datetime.datetime.combine(DAY, datetime.time(22)), 0.0, 0, False, True
    while now < until:
        state = {"status": "charging", "port": "on", "power": 11000} if on else PLUGGED_IN
        snap = _quarters(snapshot(now, level=round(level, 2), settings=settings, **state))
        if prices:
            prices(snap, now)
        if first:
            assert engine.run_job(snap, engine.startup, {}).error is None
            engine.hour_choices = choice or {}
            first = False
        if now.minute == 0:
            assert engine.run_job(snap, engine.price_update).error is None
        result = engine.run_job(snap, engine.charge_if_needed, True)
        assert result.error is None and engine.charger_mode == "normal", result.error
        hours = _hours(engine)
        for _ in range(every):
            row = hours.get(now)
            if row:
                cost, level = cost + row["Cost"], level + row["battery_level"]
            starts += bool(row) and not on
            on = bool(row)
            now += QUARTER
    return cost, starts, level, engine


@pytest.mark.parametrize("stays", [False, True], ids=["locked", "stays"])
def test_the_whole_night_in_the_engine_costs_no_more_than_the_limit(stays: bool) -> None:
    """In all the night costs at most the limit more than without it, and the car gets the same. With what the feature did not cause in it: an
    hour the user chose, dear hours now for the daily minimum and prices that change at midnight; and a car that stays after its departure."""
    settings, kwargs = {"charging_method": "smart", **WORK}, {}
    if stays:
        kwargs["until"] = FRIDAY_7 + datetime.timedelta(hours=1)
    else:
        def prices(snap, now: datetime.datetime) -> None:
            if now.hour < 20:  # from midnight on, every other quarter is dearer
                for row in snap.price_data["attributes"]["sensor.price"]["raw_today"]:
                    row["price"] = round(row["price"] + (0.4 if datetime.datetime.fromisoformat(row["hour"]).minute in (0, 30) else 0.0), 3)

        settings["min_daily_battery_level"] = 40.0
        chosen = datetime.datetime.combine(DAY, datetime.time(23))
        kwargs.update(prices=prices, choice={chosen.replace(tzinfo=TZ).astimezone(datetime.UTC): CHARGE})
    limit = 1.0
    plain_cost, plain_starts, plain_level, _ = _night(0.0, settings=settings, **kwargs)
    cost, starts, level, engine = _night(limit, settings=settings, **kwargs)
    assert level == pytest.approx(plain_level, abs=0.3)
    assert cost - plain_cost <= limit + 0.1, (cost, plain_cost)
    assert starts < plain_starts
    # the count is what it did cost, not what the rules pay themselves
    assert engine.blocks_ledger["spent"] == pytest.approx(max(cost - plain_cost, 0.0), abs=0.2) and engine.blocks_ledger["spent"] > 0.0


def test_a_shadow_plan_leaves_the_count_alone() -> None:
    settings = {"charging_method": "smart", **WORK}
    engine, _ = _plan(5.0, settings=settings, level=30)
    ledger, before, plan = engine.blocks_ledger, deepcopy(engine.blocks_ledger), deepcopy(engine.blocks_plan)
    shadows = []
    now = datetime.datetime.combine(DAY, datetime.time(21))
    result = engine.run_job(_quarters(snapshot(now, settings=settings, level=30, **PLUGGED_IN)), lambda: shadows.append(engine.shadow_plan({"charging_method": "weekly"})))
    assert result.error is None and shadows[0].charge_hours
    assert engine.blocks_ledger is ledger and ledger == before and engine.blocks_plan == plan


async def test_a_backup_keeps_the_count_of_the_charge_that_goes_on() -> None:
    """The count in a backup is of a charge long gone: the one of now stays, or there is none."""
    saved: dict = {}
    current: dict = {"blocks_ledger": _ledger()}

    async def load() -> dict:
        return {"runtime": current}

    async def save(name: str, raw) -> None:
        saved[name] = raw

    storage = SimpleNamespace(async_load_raw=load, async_save=save)
    backup = {"databases": {"runtime": {"blocks_ledger": _ledger(spent=9.0), "other": "backup"}}}
    await async_restore_databases(storage, backup)
    assert saved["runtime"]["blocks_ledger"] == _ledger() and saved["runtime"]["other"] == "backup"
    current.clear()
    await async_restore_databases(storage, backup)
    assert saved["runtime"]["blocks_ledger"] is None


# ---------------------------------------------------------------------- #
# the setting
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize(("currency", "unit"), [("EUR", "€"), ("DKK", "kr")])
def test_the_field_is_an_amount_in_the_users_currency(currency: str, unit: str) -> None:
    schema = build_schema(["fewer_starts_max_cost"], const.default_options(), currency=currency).schema
    [(marker, field)] = schema.items()
    assert marker.default() == 0.0 and field.config["unit_of_measurement"] == unit
    assert "fewer_starts_max_cost" in const.FLOW_STEPS["ev_specs"]


def test_every_language_has_the_field_and_the_line() -> None:
    root = Path(const.__file__).parents[1]
    for path in [root / "strings.json", *sorted((root / "translations").glob("*.json"))]:
        data = json.loads(path.read_text(encoding="utf-8"))
        for flow in ("config", "options"):
            step = data[flow]["step"]["ev_specs"]
            assert step["data"]["fewer_starts_max_cost"] and "0 = " in step["data_description"]["fewer_starts_max_cost"], path.name
    for path in sorted((root / "texts").glob("*.json")):
        line = json.loads(path.read_text(encoding="utf-8"))["ui"]["cheap_grid_charge_hours"]["fewer_starts"]
        assert all(name in line for name in ("{starts}", "{before}", "{extra}", "{valuta}")), path.name
