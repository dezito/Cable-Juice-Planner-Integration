"""The helpers the future-charging rules share: where a booked charge is counted in the days' battery levels."""
from __future__ import annotations

import datetime
from types import SimpleNamespace

import pytest

from custom_components.cable_juice_planner import const
from custom_components.cable_juice_planner.engine import CJPEngine

from .test_engine import DAY, OPTIONS, TEXTS
from .test_smart_charging import _plan, _set_prices

LEVEL_LISTS = ("battery_level_before_work", "battery_level_after_work", "battery_level_at_midnight")


def _days(count: int) -> dict:
    return {day: {key: [] for key in LEVEL_LISTS} for day in range(count)}


@pytest.mark.parametrize(
    ("day", "what_day", "midnight"),
    [
        (0, 0, [1]),  # today's charge for today
        (1, 0, [1, 1]),  # today's hours before work, booked for tomorrow: once in today's midnight level, not twice
        (2, 0, [1, 1, 1]),
        (1, 1, [1, 1]),  # tomorrow's hours before work: also in today's midnight level (the day before)
        (2, 1, [1, 1, 1]),
        (2, 2, [0, 1, 1]),
    ],
)
def test_a_charge_before_work_counts_once_in_each_midnight_level(day: int, what_day: int, midnight: list[int]) -> None:
    engine = CJPEngine(const.build_config(OPTIONS), "cjp_test", TEXTS)
    ctx = SimpleNamespace(charging_plan=_days(3), sub_func_name="test")

    engine.add_charging_to_days(ctx, day, what_day, "battery_level_before_work", 5.0)

    booked = [ctx.charging_plan[i]["battery_level_at_midnight"] for i in range(len(midnight))]
    assert booked == [[5.0] * count for count in midnight]


def test_todays_hours_booked_for_tomorrow_count_once_and_leave_room_for_the_rest() -> None:
    """Thursday 00:30, work at 07:00 today and tomorrow. Today's level covers today, tomorrow's does not, and today's cheap
    night hours before work are booked for it, all it needs (and some for a later day). Today's level at midnight is then
    the level after today's work: nothing else changes it (no solar, no trip, no day off). Counted twice, the level looked
    full at the max recommended one, the rest was refused and tomorrow's departure was short."""
    work = {"workplan_charging": True, "typical_daily_distance": 0.0}
    for day, distance in (("thursday", 30.0), ("friday", 100.0)):
        work.update({
            f"workday_{day}": True,
            f"workday_departure_{day}": datetime.time(7),
            f"workday_homecoming_{day}": datetime.time(15),
            f"workday_distance_needed_{day}": distance,
        })

    def cheap_night(snap) -> None:
        _set_prices(snap, DAY, lambda hour: 0.05 if 1 <= hour < 6 else 2.0)

    engine, _ = _plan(0, 30, level=40.0, settings=work, edit=cheap_night)

    today = engine.charging_plan[0]
    booked_before_work = today["battery_level_before_work_sum"] - 40.0
    assert booked_before_work > 40.0, booked_before_work
    assert today["battery_level_at_midnight_sum"] == pytest.approx(today["battery_level_after_work_sum"])
    tomorrow = engine.charging_plan[1]
    assert tomorrow.get("departure_shortfall") is None, tomorrow["departure_shortfall"]
    assert tomorrow["battery_level_before_work_sum"] >= tomorrow["work_battery_level_needed"] + engine.get_min_daily_battery_level() - 0.5
